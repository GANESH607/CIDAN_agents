import logging
from typing import Any

from langgraph.graph import END, StateGraph

from cidan.agents import circular_understanding, policy_mapping, reporting, rule_authoring
from cidan.agents import testing_validation
from cidan.ingestion.retrieval import retrieve
from cidan.ingestion.vector_store import ingest
from cidan.models import Obligation, PolicyFinding
from cidan.workflow.state import WorkflowState

logger = logging.getLogger(__name__)

BLOCKED_AFTER = {
    "ingestion": ["circular_understanding", "policy_mapping", "rule_authoring", "testing_validation", "impact_reporting"],
    "circular_understanding": ["policy_mapping", "rule_authoring", "testing_validation", "impact_reporting"],
    "policy_mapping": ["rule_authoring", "testing_validation", "impact_reporting"],
    "rule_authoring": ["testing_validation", "impact_reporting"],
    "testing_validation": ["impact_reporting"],
    "impact_reporting": [],
}


def build_graph() -> Any:
    def failure(stage: str, exc: Exception) -> dict:
        err_msg = f"[ERROR] ❌ Workflow stage '{stage}' failed: {exc}"
        print(err_msg, flush=True)
        logger.exception("Workflow stage failed: %s", stage)
        return {
            "stage": "failed",
            "failed_stage": stage,
            "blocked_stages": BLOCKED_AFTER[stage],
            "error": f"{stage}: {exc}",
        }

    def ingest_node(_state: WorkflowState) -> dict:
        try:
            workflow_id = _state.get("workflow_id", "unknown")
            if not _state.get("workflow_id"):
                raise ValueError("A workflow identifier is required.")

            print("\n" + "=" * 80, flush=True)
            print(f"[CIDAN PIPELINE] 🚀 Starting Compliance Workflow: {workflow_id}", flush=True)
            print("[INGESTION] 🔄 Ingestion & Vector Retrieval running...", flush=True)
            ingest()
            from cidan.ingestion.retrieval import retrieve_all
            # Pass ALL regulatory-type docs AND baseline/policy docs to Agent 1, tagged by role
            reg_types = ("circular", "amendment", "standalone_document", "unknown")
            base_types = ("policy_handbook", "baseline_policy")

            all_docs = []
            for t in reg_types:
                for doc in retrieve_all(t):
                    doc.metadata["role"] = "regulatory"
                    all_docs.append(doc)
            for t in base_types:
                for doc in retrieve_all(t):
                    doc.metadata["role"] = "baseline"
                    all_docs.append(doc)

            if not all_docs:
                for doc in retrieve_all(None):
                    dtype = doc.metadata.get("document_type", "unknown")
                    doc.metadata["role"] = "baseline" if dtype in base_types else "regulatory"
                    all_docs.append(doc)

            print(f"[INGESTION] ✅ Ingestion completed: Retrieved {len(all_docs)} passages from vector store.", flush=True)
            return {
                "documents": all_docs,
                "stage": "ingested",
                "error": None,
            }
        except Exception as exc:
            return failure("ingestion", exc)

    def understand_node(state: WorkflowState) -> dict:
        try:
            print("\n" + "=" * 80, flush=True)
            print("[AGENT 1] 🤖 AGENT 1 RUNNING: Circular Understanding & Obligation Extraction...", flush=True)
            doc_count = len(state.get("documents", []))
            print(f"[AGENT 1] 📄 Parsing regulatory circular passages ({doc_count} chunks)...", flush=True)

            results = circular_understanding.run(
                state["documents"],
                workflow_id=state.get("workflow_id"),
            )
            obligations = [item.model_dump(mode="json") for item in results]
            print(f"[AGENT 1] ✅ AGENT 1 COMPLETED: Extracted {len(obligations)} regulatory obligations successfully!", flush=True)
            for idx, obl in enumerate(obligations[:3], start=1):
                print(f"[AGENT 1]   • [{obl.get('obligation_id', f'OBL-{idx}')}] {obl.get('clause_id', '')}: {obl.get('text', '')[:90]}...", flush=True)
            print("=" * 80 + "\n", flush=True)
            return {"obligations": obligations, "stage": "understood"}
        except Exception as exc:
            return failure("circular_understanding", exc)

    def mapping_node(state: WorkflowState) -> dict:
        try:
            print("\n" + "=" * 80, flush=True)
            print("[AGENT 2] 🤖 AGENT 2 RUNNING: Policy Mapping & Gap Analysis...", flush=True)
            obligations = [Obligation.model_validate(item) for item in state["obligations"]]
            from cidan.ingestion.retrieval import retrieve_policy_candidates

            print(f"[AGENT 2] 🔍 Cross-referencing {len(obligations)} obligations against bank internal policy handbook...", flush=True)
            findings = []
            workflow_id = state.get("workflow_id")
            for idx, obligation in enumerate(obligations, start=1):
                policy_docs = retrieve_policy_candidates(obligation, top_k=8)
                mapped = policy_mapping.run(
                    [obligation],
                    policy_docs,
                    workflow_id=None,
                )
                findings.extend(mapped)
                status_label = mapped[0].status if mapped else "requires_human_review"
                print(f"[AGENT 2]   [{idx}/{len(obligations)}] Obligation {obligation.obligation_id} -> Finding: {status_label}", flush=True)

            if workflow_id:
                policy_mapping._save_outputs(workflow_id, obligations, findings)

            findings_json = [item.model_dump(mode="json") for item in findings]
            print(f"[AGENT 2] ✅ AGENT 2 COMPLETED: Identified {len(findings_json)} policy gaps and alignment findings!", flush=True)
            print("=" * 80 + "\n", flush=True)
            return {"findings": findings_json, "stage": "mapped"}
        except Exception as exc:
            return failure("policy_mapping", exc)

    def author_node(state: WorkflowState) -> dict:
        try:
            print("\n" + "=" * 80, flush=True)
            print("[AGENT 3] 🤖 AGENT 3 RUNNING: Rule Authoring & Synthesis...", flush=True)
            findings = [PolicyFinding.model_validate(item) for item in state["findings"]]
            workflow_id = state.get("workflow_id")
            print(f"[AGENT 3] ✍️ Synthesizing declarative rule proposals for {len(findings)} findings...", flush=True)

            proposals = rule_authoring.run(
                state["obligations"], findings, workflow_id=workflow_id
            )
            proposals_json = [item.model_dump(mode="json") for item in proposals]
            print(f"[AGENT 3] ✅ AGENT 3 COMPLETED: Authored {len(proposals_json)} compliance rule proposals!", flush=True)
            for idx, p in enumerate(proposals_json[:3], start=1):
                print(f"[AGENT 3]   • Rule {p.get('rule_id', idx)}: {p.get('title', 'Rule Proposal')} (Status: {p.get('status', 'draft')})", flush=True)
            print("=" * 80 + "\n", flush=True)
            return {"proposals": proposals_json, "stage": "authored"}
        except Exception as exc:
            return failure("rule_authoring", exc)

    def test_node(state: WorkflowState) -> dict:
        try:
            print("\n" + "=" * 80, flush=True)
            print("[AGENT 4] 🤖 AGENT 4 RUNNING: Testing & Sandbox Validation...", flush=True)
            from cidan.models import RuleProposal
            tested = []
            summaries = []
            sandbox_suites = []

            print(f"[AGENT 4] 🧪 Generating and executing synthetic validation test suites for {len(state['proposals'])} rules...", flush=True)
            for idx, proposal_data in enumerate(state["proposals"], start=1):
                proposal_model = RuleProposal.model_validate(proposal_data)
                summary = testing_validation.run(proposal_model)
                summaries.append(summary)
                print(f"[AGENT 4]   [{idx}/{len(state['proposals'])}] Rule {proposal_model.rule_id}: {summary.total} tests executed (Passed: {summary.passed}, Failed: {summary.failed})", flush=True)

                updated = dict(proposal_data)
                updated["status"] = "draft"
                tested.append(updated)
                if summary.sandbox_suite_id:
                    from cidan.sandbox.service import get_suite

                    sandbox_suites.append(get_suite(summary.sandbox_suite_id))

            total_cases = sum(s.total for s in summaries)
            total_passed = sum(s.passed for s in summaries)
            print(f"[AGENT 4] ✅ AGENT 4 COMPLETED: Validation finished ({total_passed}/{total_cases} test cases passed across all rules)!", flush=True)
            print("=" * 80 + "\n", flush=True)
            return {
                "proposals": tested,
                "tests": [item.model_dump(mode="json") for item in summaries],
                "sandbox_suites": sandbox_suites,
                "stage": "tested",
            }
        except Exception as exc:
            return failure("testing_validation", exc)

    def report_node(state: WorkflowState) -> dict:
        try:
            print("\n" + "=" * 80, flush=True)
            print("[REPORTING] 📊 REPORTING AGENT RUNNING: Generating Final Compliance Report...", flush=True)
            from cidan.models import RuleProposal, TestSummary

            report_data = reporting.run(
                [Obligation.model_validate(item) for item in state["obligations"]],
                [PolicyFinding.model_validate(item) for item in state["findings"]],
                [RuleProposal.model_validate(item) for item in state["proposals"]],
                [TestSummary.model_validate(item) for item in state["tests"]],
                state.get("sandbox_suites", []),
            )
            print("[REPORTING] ✅ REPORTING AGENT COMPLETED: Executive summary, risk metrics, and audit pack synthesized!", flush=True)
            print("=" * 80, flush=True)
            print(f"[CIDAN PIPELINE] 🎉 ALL 4 AGENTS COMPLETED SUCCESSFULLY! Workflow ready for review.", flush=True)
            print("=" * 80 + "\n", flush=True)
            return {"report": report_data, "stage": "awaiting_human_review"}
        except Exception as exc:
            return failure("impact_reporting", exc)

    builder = StateGraph(WorkflowState)
    for name, node in [
        ("ingest", ingest_node),
        ("understand", understand_node),
        ("map", mapping_node),
        ("author", author_node),
        ("test", test_node),
        ("report", report_node),
    ]:
        builder.add_node(name, node)
    builder.set_entry_point("ingest")
    chain = [("ingest", "understand"), ("understand", "map"), ("map", "author"),
             ("author", "test"), ("test", "report")]
    for current, following in chain:
        builder.add_conditional_edges(
            current,
            lambda state: "stop" if state.get("error") else "continue",
            {"stop": END, "continue": following},
        )
    builder.add_edge("report", END)
    return builder.compile()


def run_graph(workflow_id: str) -> dict[str, Any]:
    graph = build_graph()
    return graph.invoke({"workflow_id": workflow_id, "stage": "started", "error": None})
