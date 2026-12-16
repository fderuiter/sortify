"""Clinical Research & Regulatory Document Sorting Strategy.

Classifies and sorts documents according to DIA TMF (Trial Master File) Reference Model
and ICH-GCP Investigator Site File (ISF) regulatory binder structures with compliance gap analysis.
"""

import logging
import os
import re
from typing import Any

from smart_autosorter.core.analyzer import SortingPlan, _validate_sorting_plan_nodes
from smart_autosorter.core.analyzer_strategies import IsolatedStrategyMixin
from smart_autosorter.core.path_utils import sanitize_name
from smart_autosorter.plugins.clinical_compliance.clinical_compliance import (
    ClinicalComplianceEngine,
)
from smart_autosorter.plugins.clinical_compliance.clinical_renamer import (
    ClinicalRenamer,
)
from smart_autosorter.plugins.clinical_compliance.clinical_taxonomy import (
    CLINICAL_ARTIFACTS,
    ClinicalArtifactDefinition,
)

logger = logging.getLogger(__name__)


def _resolve_clinical_folder_parts(
    artifact: ClinicalArtifactDefinition | None, mode: str
) -> list[str]:
    """Resolve TMF, ISF, ancillary, or unclassified folder path segments."""
    if artifact is None or artifact.artifact_id == "unclassified":
        return ["Unclassified_Review"]
    if artifact.artifact_id == "99.01.01":
        return ["Ancillary_Non_TMF"]
    if mode == "isf":
        return [sanitize_name(artifact.isf_section)]
    return [sanitize_name(artifact.tmf_zone), sanitize_name(artifact.tmf_section)]


class ClinicalTMFStrategy(IsolatedStrategyMixin):
    """Strategy that classifies documents into clinical trial regulatory structures."""

    def __init__(
        self,
        mode: str = "tmf",
        smart_renaming: bool = False,
        generate_audit_report: bool = True,
    ):
        super().__init__()
        self.mode = (
            mode  # 'tmf' (Sponsor Zone > Section) or 'isf' (Site Binder Sections)
        )
        self.smart_renaming = smart_renaming
        self.generate_audit_report = generate_audit_report
        self.compliance_engine = ClinicalComplianceEngine()
        self.last_compliance_result: Any = None
        self.last_classified_artifacts: dict[
            str, ClinicalArtifactDefinition | None
        ] = {}
        self.last_classified_map: dict[str, str] = {}

    def _classify_document(
        self,
        filename: str,
        text: str,
        confidence_threshold: float = 3.0,
    ) -> tuple[ClinicalArtifactDefinition | None, float]:
        """Match document against clinical artifact signatures and keyword weights."""
        best_artifact: ClinicalArtifactDefinition | None = None
        best_score = 0.0

        clean_text = text or ""
        clean_fn = os.path.basename(filename)

        for artifact in CLINICAL_ARTIFACTS:
            score = 0.0

            # 1. Regex signatures (+10.0 per match)
            for sig in artifact.regex_signatures:
                if sig.search(clean_text):
                    score += 10.0

            # 2. Filename patterns (+6.0 per match)
            for fn_pat in artifact.filename_patterns:
                if fn_pat.search(clean_fn):
                    score += 6.0

            # 3. Keyword matches (+1.5 per keyword)
            for kw in artifact.keywords:
                if re.search(rf"\b{re.escape(kw)}\b", clean_text, re.IGNORECASE):
                    score += 1.5

            if score > best_score:
                best_score = score
                best_artifact = artifact

        if best_score >= confidence_threshold:
            return best_artifact, best_score

        return None, best_score

    def generate_plan(
        self,
        filenames: list[str],
        documents: list[str],
        max_folders: int = 15,
        stop_words: set | None = None,
        max_depth: int = 5,
        max_features: int = 3,
        pre_fetched_vectors: list[list] | None = None,
        cancel_check=None,
        pre_fetched_corpus: Any | None = None,
    ) -> tuple[dict, float]:
        """Generate a structured clinical regulatory sorting plan and compliance audit."""
        self._error = 0.0
        plan: dict = {}
        classified_map: dict[str, str] = {}  # filename -> artifact_id
        self.last_classified_artifacts = {}
        self.last_classified_map = classified_map

        doc_map = dict(zip(filenames, documents))

        for idx, fn in enumerate(filenames):
            if cancel_check and cancel_check():
                logger.info("Clinical classification cancelled by user.")
                break

            doc_text = doc_map.get(fn, "")
            artifact, _score = self._classify_document(fn, doc_text)
            self.last_classified_artifacts[fn] = artifact

            classified_map[fn] = artifact.artifact_id if artifact else "unclassified"
            leaf_node: dict[str, Any] = {
                "__type__": "file",
                "relative_source": fn,
                "source_path": fn,
                "routed_by": f"clinical_{self.mode}",
            }
            if artifact is not None and self.smart_renaming:
                leaf_node["target_filename"] = (
                    ClinicalRenamer.generate_standard_filename(
                        fn, artifact.name, doc_text
                    )
                )
            self._insert_into_plan(
                plan,
                _resolve_clinical_folder_parts(artifact, self.mode),
                fn,
                leaf_node,
            )

        # Evaluate compliance gap analysis
        base_dir_val = getattr(self, "base_dir", "") or ""
        compliance_result = self.compliance_engine.evaluate_compliance(
            classified_map, filenames, base_dir=base_dir_val
        )
        self.last_compliance_result = compliance_result

        # Generate audit reports if requested and base_dir is valid
        if self.generate_audit_report and base_dir_val and os.path.isdir(base_dir_val):
            self.compliance_engine._write_audit_reports(
                compliance_result, base_dir_val, suppress_errors=True, log=logger
            )

        validated_plan = _validate_sorting_plan_nodes(plan)
        return SortingPlan(plan=validated_plan), 0.0

    def _insert_into_plan(
        self,
        plan: dict,
        folder_path: list[str],
        filename: str,
        leaf_node: Any,
    ) -> None:
        """Insert a file leaf node into the nested plan dictionary."""
        current = plan
        for folder in folder_path:
            if folder not in current or not isinstance(current[folder], dict):
                current[folder] = {}
            current = current[folder]
        current[filename] = leaf_node
