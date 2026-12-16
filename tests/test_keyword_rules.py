from smart_autosorter.core.analyzer import IncrementalAnalyzer, SortingPlanNode
from smart_autosorter.core.db import Database


def test_keyword_rules(session_db: Database):
    analyzer = IncrementalAnalyzer(
        max_folders=3, stop_words={"the", "and"}, db=session_db, model_path=None
    )

    corpus = {
        "file1.txt": "Semantic content here.",
        "file2.txt": "Semantic content there.",
        "file3.txt": "Semantic content everywhere.",
        "report1.txt": "This is a report.",
        "report2.txt": "Another report.",
        "misc1.txt": "Random thing.",
    }

    analyzer.partial_fit("dummy", corpus)

    class MockSettings:
        MAX_DEPTH = 5
        MAX_FEATURES = 3
        PRESERVE_HIERARCHY = False
        CONTEXTUAL_RENAMING = False
        KEYWORD_RULES = {"report": "Reports Folder"}

    # Since model is None, it returns a flat dict if no keyword rules apply.
    # Let's use a real model or a mock strategy.
    analyzer = IncrementalAnalyzer(
        max_folders=3,
        stop_words={"the", "and"},
        db=session_db,
        model_path="all-MiniLM-L6-v2",
    )
    analyzer.partial_fit("dummy", corpus)
    plan = analyzer.generate_sorting_plan("dummy", runtime_settings=MockSettings())

    # plan is nested. We can extract all top-level keys
    print("Plan:", plan)

    def find_folder_for(filename, p, current_path=""):
        curr_dict = p.plan if hasattr(p, "plan") and isinstance(p.plan, dict) else p
        if not isinstance(curr_dict, dict):
            return None
        for k, v in curr_dict.items():
            is_file = (
                v is None
                or isinstance(v, SortingPlanNode)
                or (hasattr(v, "node_type") and getattr(v, "node_type") == "file")
                or (isinstance(v, dict) and v.get("__type__") == "file")
            )
            if is_file:
                if k == filename:
                    return current_path
            else:
                res = find_folder_for(
                    filename, v, current_path + "/" + k if current_path else k
                )
                if res:
                    return res
        return None

    rep1_folder = find_folder_for("report1.txt", plan)
    assert rep1_folder == "Reports Folder"

    file1_folder = find_folder_for("file1.txt", plan)
    assert file1_folder != "Miscellaneous"


def test_empty_keyword_rules_ignored(session_db: Database):
    analyzer = IncrementalAnalyzer(
        max_folders=3, stop_words={"the", "and"}, db=session_db, model_path=None
    )

    corpus = {
        "file1.txt": "Semantic content here.",
        "file2.txt": "Semantic content there.",
    }

    class MockSettings:
        MAX_DEPTH = 5
        MAX_FEATURES = 3
        PRESERVE_HIERARCHY = False
        CONTEXTUAL_RENAMING = False
        KEYWORD_RULES = {
            "": "Empty Folder",
            "   ": "Whitespace Folder",
            "file1": "Valid Folder",
        }

    analyzer.partial_fit("dummy", corpus)
    plan = analyzer.generate_sorting_plan("dummy", runtime_settings=MockSettings())

    def find_folder_for(filename, p, current_path=""):
        curr_dict = p.plan if hasattr(p, "plan") and isinstance(p.plan, dict) else p
        if not isinstance(curr_dict, dict):
            return None
        for k, v in curr_dict.items():
            is_file = (
                v is None
                or isinstance(v, SortingPlanNode)
                or (hasattr(v, "node_type") and getattr(v, "node_type") == "file")
                or (isinstance(v, dict) and v.get("__type__") == "file")
            )
            if is_file:
                if k == filename:
                    return current_path
            else:
                res = find_folder_for(
                    filename, v, current_path + "/" + k if current_path else k
                )
                if res:
                    return res
        return None

    file1_folder = find_folder_for("file1.txt", plan)
    assert file1_folder == "Valid Folder"

    file2_folder = find_folder_for("file2.txt", plan)
    # Since file2 has no valid matching rule, it shouldn't be in the empty or whitespace folder
    assert file2_folder not in ("Empty Folder", "Whitespace Folder")
