import hmac
import logging
import tempfile
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.responses import PlainTextResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from cidan.config import ConfigurationError, get_settings
from cidan.agents.reporting import render_markdown
from cidan.ingestion.pdf_loader import classify_document, find_pdfs, ingestion_status, load_pdf
from cidan.ingestion.vector_store import ingest
from cidan.services.approval_service import approve_rule, export_preview
from cidan.services.workflow_service import execute_workflow
from cidan.sandbox.schemas import SandboxRule
from cidan.sandbox import service as sandbox_service
from cidan.workflow.persistence import load_workflow, list_workflows

import sys

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger("cidan")
logger.setLevel(logging.INFO)
bearer_scheme = HTTPBearer(auto_error=False)
app = FastAPI(
    title="CIDAN - Regulatory Circular to Live Rule Engine",
    version="0.2.0",
    description="Local synthetic compliance analysis prototype; no production deployment.",
)


def require_access_token(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> None:
    expected = get_settings().cidan_access_token
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="API access is not configured. Set CIDAN_ACCESS_TOKEN.",
        )
    if (
        credentials is None
        or credentials.scheme.casefold() != "bearer"
        or not hmac.compare_digest(
            credentials.credentials.encode("utf-8"),
            expected.encode("utf-8"),
        )
    ):
        raise HTTPException(
            status_code=401,
            detail="A valid bearer access token is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )


class ApprovalRequest(BaseModel):
    reviewer_id: str = Field(min_length=1, max_length=128)
    note: str = Field(default="", max_length=2000)


class SandboxSuiteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: str = Field(min_length=1, max_length=256)
    change_id: str = Field(min_length=1, max_length=128)
    baseline_rule: SandboxRule
    proposed_rule: SandboxRule
    unrelated_product_types: list[str] = Field(min_length=1)


@app.get("/health")
def health() -> dict[str, Any]:
    settings = get_settings()
    configured = settings.llm_configured and bool(settings.cidan_access_token)
    return {
        "status": "ready" if configured else "needs_configuration",
        "llm_configured": settings.llm_configured,
        "access_control_configured": bool(settings.cidan_access_token),
        "llm_provider": "groq",
        "llm_model": settings.llm_model,
        "llm_max_output_tokens": settings.llm_max_output_tokens,
        "sandbox_llm_max_output_tokens": settings.sandbox_llm_max_output_tokens,
        "embedding_model": settings.embedding_model,
        "embedding_provider": "fastembed_local",
        "source_directory": str(settings.source_pdf_directory),
        "message": (
            None if configured
            else "Configure GROQ_API_KEY and CIDAN_ACCESS_TOKEN before using protected API operations."
        ),
    }


@app.get("/documents")
def documents(_: None = Depends(require_access_token)) -> dict[str, Any]:
    settings = get_settings()
    pdfs = find_pdfs(settings)
    statuses = ingestion_status(settings)
    return {
        "expected_count": 2,
        "found_count": len(pdfs),
        "source_directory": str(settings.source_pdf_directory),
        "documents": [
            {
                "filename": path.name,
                "document_type": classify_document(path),
                "size_bytes": path.stat().st_size,
                "ingestion_status": statuses.get(path.name, "not_indexed"),
            }
            for path in pdfs
        ],
        "ready": len(pdfs) == 2,
    }


@app.post("/documents/upload", status_code=201)
async def upload_documents(
    handbook: UploadFile = File(..., description="Text-readable PDF handbook/policy"),
    circular: UploadFile = File(..., description="Text-readable PDF circular/regulation"),
    _: None = Depends(require_access_token),
) -> dict[str, Any]:
    print("\n" + "=" * 80, flush=True)
    print(f"[CIDAN VIRTUSA AGENT] 📥 REQUEST RECEIVED: POST /documents/upload", flush=True)
    print(f"[CIDAN VIRTUSA AGENT] 📄 Circular File: '{circular.filename}'", flush=True)
    print(f"[CIDAN VIRTUSA AGENT] 📘 Handbook File: '{handbook.filename}'", flush=True)
    print("=" * 80 + "\n", flush=True)

    settings = get_settings()
    uploads = [
        (handbook, "policy_handbook"),
        (circular, "circular"),
    ]
    validated: list[tuple[UploadFile, str, bytes]] = []
    for upload, expected_type in uploads:
        filename = Path((upload.filename or "").replace("\\", "/")).name
        if not filename or Path(filename).suffix.casefold() != ".pdf":
            raise HTTPException(status_code=400, detail="Upload exactly two PDF files.")
        if classify_document(Path(filename)) != expected_type:
            expected_label = (
                "handbook/policy/rules"
                if expected_type == "policy_handbook"
                else "circular/regulatory/rbi"
            )
            raise HTTPException(
                status_code=400,
                detail=f"{expected_type} file name must contain one of: {expected_label}.",
            )
        content = await upload.read(settings.max_pdf_bytes + 1)
        if len(content) > settings.max_pdf_bytes:
            raise HTTPException(status_code=413, detail=f"{filename} exceeds the 25 MB limit.")
        validated.append((upload, filename, content))

    if validated[0][1].casefold() == validated[1][1].casefold():
        raise HTTPException(status_code=400, detail="Use distinct filenames for the two PDFs.")

    source_directory = settings.source_pdf_directory
    source_directory.mkdir(parents=True, exist_ok=True)
    staged_files: list[tuple[Path, str]] = []
    try:
        with tempfile.TemporaryDirectory(prefix=".cidan-upload-", dir=source_directory) as staging:
            staging_directory = Path(staging)
            for index, (_, filename, content) in enumerate(validated):
                staged_path = staging_directory / f"validated-{index}.pdf"
                staged_path.write_bytes(content)
                load_pdf(staged_path, settings.max_pdf_bytes)
                staged_files.append((staged_path, filename))

            for old_pdf in source_directory.glob("*.pdf"):
                old_pdf.unlink()
            for staged_path, filename in staged_files:
                staged_path.replace(source_directory / filename)
    except (OSError, ValueError) as exc:
        logger.exception("Source PDF upload failed")
        print(f"[CIDAN VIRTUSA AGENT] ❌ Upload validation failed: {exc}", flush=True)
        raise HTTPException(
            status_code=400,
            detail=f"Could not store or validate uploaded PDFs: {exc}",
        ) from exc

    print(f"[CIDAN VIRTUSA AGENT] ✅ Both source PDFs validated & stored in {source_directory}. Ready for /ingest.", flush=True)
    return {
        "message": "Both source PDFs were stored. Run POST /ingest before analysis.",
        "documents": [
            {"filename": filename, "document_type": expected_type}
            for (_, filename, _), expected_type in zip(validated, ("policy_handbook", "circular"))
        ],
        "source_directory": str(source_directory),
    }


@app.post("/ingest")
def ingest_documents(_: None = Depends(require_access_token)) -> dict[str, Any]:
    print("\n" + "=" * 80, flush=True)
    print(f"[CIDAN VIRTUSA AGENT] 📥 REQUEST RECEIVED: POST /ingest", flush=True)
    print(f"[CIDAN VIRTUSA AGENT] 🔄 Chunking and vectorizing source PDFs into ChromaDB vector store...", flush=True)
    print("=" * 80 + "\n", flush=True)
    try:
        res = ingest()
        print(f"[CIDAN VIRTUSA AGENT] ✅ Ingestion complete: {res.get('indexed_chunks', 0)} chunks vectorized.", flush=True)
        return res
    except ConfigurationError as exc:
        print(f"[CIDAN VIRTUSA AGENT] ❌ Configuration error during ingestion: {exc}", flush=True)
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        print(f"[CIDAN VIRTUSA AGENT] ❌ Value error during ingestion: {exc}", flush=True)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        print(f"[CIDAN VIRTUSA AGENT] ❌ Files not found: {exc}", flush=True)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        if isinstance(exc, ConfigurationError):
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        logger.exception("Document ingestion failed")
        print(f"[CIDAN VIRTUSA AGENT] ❌ Ingestion failed: {exc}", flush=True)
        raise HTTPException(status_code=502, detail="Ingestion failed; check local logs.") from exc


@app.post("/workflows/analyze", status_code=201)
def analyze(_: None = Depends(require_access_token)) -> dict[str, Any]:
    print("\n" + "=" * 80, flush=True)
    print(f"[CIDAN VIRTUSA AGENT] 📥 REQUEST RECEIVED: POST /workflows/analyze", flush=True)
    print(f"[CIDAN VIRTUSA AGENT] 🚀 Starting 4 Autonomous Agents Execution Pipeline...", flush=True)
    print("=" * 80 + "\n", flush=True)
    try:
        result = execute_workflow()
        print(f"[CIDAN VIRTUSA AGENT] ✅ Analysis workflow completed with stage: '{result.get('stage')}'", flush=True)
    except Exception as exc:
        logger.exception("Workflow execution failed unexpectedly")
        print(f"[CIDAN VIRTUSA AGENT] ❌ Workflow execution failed: {exc}", flush=True)
        raise HTTPException(status_code=500, detail="Workflow failed; check local logs.") from exc
    if result.get("error"):
        status = 503 if "GROQ_API_KEY" in result["error"] else 502
        print(f"[CIDAN VIRTUSA AGENT] ⚠️ Workflow finished with error: {result['error']}", flush=True)
        raise HTTPException(
            status_code=status,
            detail={"message": result["error"], "workflow_id": result["workflow_id"]},
        )
    return result


@app.get("/workflows")
def workflows(_: None = Depends(require_access_token)) -> list[dict[str, Any]]:
    return [
        {
            "workflow_id": workflow["workflow_id"],
            "stage": workflow.get("stage"),
            "error": workflow.get("error"),
        }
        for workflow in list_workflows()
    ]


@app.get("/workflows/{workflow_id}")
def workflow_result(
    workflow_id: str,
    _: None = Depends(require_access_token),
) -> dict[str, Any]:
    try:
        return load_workflow(workflow_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/workflows/{workflow_id}/report")
def workflow_report(
    workflow_id: str,
    _: None = Depends(require_access_token),
) -> dict[str, Any]:
    result = workflow_result(workflow_id)
    if "report" not in result:
        raise HTTPException(status_code=409, detail="Report is unavailable because the workflow did not complete.")
    return result["report"]


@app.get("/workflows/{workflow_id}/report/markdown")
def workflow_report_markdown(
    workflow_id: str,
    _: None = Depends(require_access_token),
) -> PlainTextResponse:
    report = workflow_report(workflow_id)
    return PlainTextResponse(render_markdown(report), media_type="text/markdown")


@app.get("/rules")
def rules(_: None = Depends(require_access_token)) -> list[dict[str, Any]]:
    from cidan.services import agent3_storage
    seen_rule_ids = set()
    result = []
    for workflow in list_workflows():
        wf_id = workflow.get("workflow_id", "")
        for proposal in workflow.get("proposals", []):
            r_id = proposal.get("rule_id")
            if r_id and r_id not in seen_rule_ids:
                seen_rule_ids.add(r_id)
                result.append({"workflow_id": wf_id, **proposal})
    for wf_id in agent3_storage.list_agent3_workflows():
        try:
            stored = agent3_storage.load_rule_proposals(wf_id)
            for proposal in stored.get("proposals", []):
                r_id = proposal.get("rule_id")
                if r_id and r_id not in seen_rule_ids:
                    seen_rule_ids.add(r_id)
                    result.append({"workflow_id": wf_id, **proposal})
        except Exception:
            pass
    return result


@app.get("/rules/{rule_id}")
def get_rule(
    rule_id: str,
    _: None = Depends(require_access_token),
) -> dict[str, Any]:
    from cidan.services import agent3_storage
    for workflow in list_workflows():
        for proposal in workflow.get("proposals", []):
            if proposal.get("rule_id") == rule_id:
                return {"workflow_id": workflow["workflow_id"], **proposal}
    for wf_id in agent3_storage.list_agent3_workflows():
        try:
            stored = agent3_storage.load_rule_proposals(wf_id)
            for proposal in stored.get("proposals", []):
                if proposal.get("rule_id") == rule_id:
                    return {"workflow_id": wf_id, **proposal}
        except Exception:
            pass
    raise HTTPException(status_code=404, detail=f"Rule not found: {rule_id}")


@app.post("/rules/{rule_id}/approve")
def approve(
    rule_id: str,
    request: ApprovalRequest,
    _: None = Depends(require_access_token),
) -> dict[str, Any]:
    try:
        return approve_rule(rule_id, request.reviewer_id, request.note)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/rules/{rule_id}/export-preview")
def preview_export(rule_id: str, _: None = Depends(require_access_token)) -> dict[str, Any]:
    try:
        return export_preview(rule_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/sandbox/suites", status_code=201)
def create_sandbox_suite(
    request: SandboxSuiteRequest,
    _: None = Depends(require_access_token),
) -> dict[str, Any]:
    if request.change_id != request.proposed_rule.change_id:
        raise HTTPException(
            status_code=422,
            detail="change_id must match the proposed rule's change_id.",
        )
    try:
        return sandbox_service.generate_suite(
            document_id=request.document_id,
            change_id=request.change_id,
            baseline_rule=request.baseline_rule,
            proposed_rule=request.proposed_rule,
            unrelated_product_types=request.unrelated_product_types,
        )
    except ConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Sandbox test generation failed")
        raise HTTPException(
            status_code=502,
            detail="Test generation failed; no successful suite was created.",
        ) from exc


@app.get("/sandbox/suites")
def sandbox_suites(_: None = Depends(require_access_token)) -> list[dict[str, Any]]:
    return sandbox_service.list_suites()


@app.get("/sandbox/suites/{suite_id}")
def sandbox_suite(
    suite_id: str,
    _: None = Depends(require_access_token),
) -> dict[str, Any]:
    try:
        return sandbox_service.get_suite(suite_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/sandbox/suites/{suite_id}/execute")
def execute_sandbox_suite(
    suite_id: str,
    _: None = Depends(require_access_token),
) -> dict[str, Any]:
    try:
        return sandbox_service.run_suite(suite_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/sandbox/suites/{suite_id}/history")
def sandbox_suite_history(
    suite_id: str,
    _: None = Depends(require_access_token),
) -> list[dict[str, Any]]:
    try:
        return sandbox_service.get_history(suite_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Agent 1 — Obligation Extraction Endpoints
# ---------------------------------------------------------------------------

@app.get("/workflows/{id}/agents/obligation-extraction")
def get_agent1_overview(
    id: str,
    _: None = Depends(require_access_token),
) -> dict[str, Any]:
    from cidan.services import agent1_storage
    try:
        return agent1_storage.load_agent1_summary(id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/workflows/{id}/agents/obligation-extraction/obligations")
def get_agent1_obligations(
    id: str,
    _: None = Depends(require_access_token),
) -> dict[str, Any]:
    from cidan.services import agent1_storage
    try:
        return agent1_storage.load_extracted_obligations(id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/workflows/{id}/agents/obligation-extraction/comparison")
def get_agent1_comparison(
    id: str,
    _: None = Depends(require_access_token),
) -> dict[str, Any]:
    from cidan.services import agent1_storage
    try:
        return agent1_storage.load_amendment_comparison(id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/workflows/{id}/agents/obligation-extraction/evidence")
def get_agent1_evidence(
    id: str,
    _: None = Depends(require_access_token),
) -> dict[str, Any]:
    from cidan.services import agent1_storage
    try:
        return agent1_storage.load_evidence_and_citations(id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/workflows/{id}/agents/obligation-extraction/metrics")
def get_agent1_metrics(
    id: str,
    _: None = Depends(require_access_token),
) -> dict[str, Any]:
    from cidan.services import agent1_storage
    try:
        return agent1_storage.load_coverage_report(id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Agent 3 — Rule Proposal Endpoints
# ---------------------------------------------------------------------------

@app.get("/workflows/{id}/agents/rule-proposal")
@app.get("/workflows/{id}/agents/rule-authoring")
def get_agent3_overview(
    id: str,
    _: None = Depends(require_access_token),
) -> dict[str, Any]:
    from cidan.services import agent3_storage
    try:
        return agent3_storage.load_rule_summary(id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/workflows/{id}/agents/rule-proposal/proposals")
@app.get("/workflows/{id}/agents/rule-authoring/proposals")
def get_agent3_proposals(
    id: str,
    _: None = Depends(require_access_token),
) -> dict[str, Any]:
    from cidan.services import agent3_storage
    try:
        return agent3_storage.load_rule_proposals(id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/workflows/{id}/agents/rule-proposal/evidence")
@app.get("/workflows/{id}/agents/rule-authoring/evidence")
def get_agent3_evidence(
    id: str,
    _: None = Depends(require_access_token),
) -> dict[str, Any]:
    from cidan.services import agent3_storage
    try:
        return agent3_storage.load_evidence_and_citations(id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/workflows/{id}/agents/rule-proposal/metadata")
@app.get("/workflows/{id}/agents/rule-authoring/metadata")
def get_agent3_metadata(
    id: str,
    _: None = Depends(require_access_token),
) -> dict[str, Any]:
    from cidan.services import agent3_storage
    try:
        return agent3_storage.load_execution_metadata(id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


