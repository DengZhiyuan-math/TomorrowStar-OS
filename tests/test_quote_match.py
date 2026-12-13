import pytest

from career_evidence_graph.quote_match import locate, owning_source


def test_exact_quote_is_found_as_is():
    assert locate("Built a Python service.", "Python service") == (8, 22, "exact")


def test_typography_is_ignored_and_source_characters_are_returned():
    text = "It’s the user’s own — design."
    start, end, how = locate(text, "it's the user's own - design")
    assert how == "typography"
    assert text[start:end] == "It’s the user’s own — design"


def test_a_folded_quote_inside_a_longer_word_is_not_found():
    assert locate("Wrote JavaScript tooling.", "java") is None


def test_a_changed_word_is_not_found():
    assert locate("Reduced latency by 40%.", "Reduced latency by 50%") is None


def test_unknown_tolerance_is_refused():
    with pytest.raises(ValueError):
        locate("text", "text", allow={"paraphrase"})


def test_owning_source_names_the_one_holder_despite_typography():
    texts = {"a": "Led the “Atlas” migration.", "b": "Wrote tests."}
    assert owning_source('the "Atlas" migration', texts) == "a"


def test_owning_source_keeps_none_when_several_or_none_hold_it():
    texts = {"a": "Used Python daily.", "b": "Taught Python."}
    assert owning_source("Python", texts) is None
    assert owning_source("Rust", texts) is None


def test_match_moves_a_curly_quote_to_the_one_source_that_holds_it():
    from career_evidence_graph.application_match import _rebind_misplaced_quotes

    sources = {
        "s1": {"available": True, "text": "Wrote tests."},
        "s2": {"available": True, "text": "Led the “Atlas” migration."},
    }
    requirement = {"citations": [{"source_id": "s1", "quote": 'the "Atlas" migration'}]}
    _rebind_misplaced_quotes(requirement, sources)
    assert requirement["citations"][0]["source_id"] == "s2"
    assert requirement["source_ids"] == ["s2"]


def test_a_quote_may_skip_whole_sentences_but_not_reword_or_cut_one():
    # 2026-11-18 (Exa): the letter writer twice left one middle sentence out of a quote.
    source = (
        "The user explained A. This is a limit. The user distinguished B; neither substitutes."
        " This does not attribute parser work. The user noted C. The answer did not establish D."
    )

    def found(quote):
        return locate(source, quote, allow={"sentences"}) is not None

    assert found("This is a limit. The user distinguished B; neither substitutes.")
    assert found(
        "The user explained A. This is a limit. The user distinguished B; neither substitutes."
        " The user noted C."
    )
    assert found("the user explained A. The user noted C.")  # typography still ignored
    assert not found("The user noted C. The user explained A.")  # order changed
    assert not found("The user explained A. The user noted C, briefly.")  # reworded
    assert not found("The user explained A. user noted C.")  # partial sentence
    assert locate(source, "The user explained A. The user noted C.") is None  # not opted in


def test_jd_tolerances_apply_only_when_opted_in():
    jd = (
        "Experience working with continuous integration (CI) pipelines.\n"
        "A Master's degree in Computer Science."
    )
    shortened = "Experience with continuous integration (CI) pipelines."
    elided = "A Master's ... in Computer Science"
    assert locate(jd, shortened) is None
    assert locate(jd, elided) is None
    start, end, how = locate(jd, shortened, allow={"shortened"})
    assert (jd[start:end], how) == (jd.splitlines()[0], "shortened")
    start, end, how = locate(jd, elided, allow={"elided"})
    assert (jd[start:end], how) == ("A Master's degree in Computer Science", "elided")


def test_one_unmarked_middle_gap_is_an_elision_of_the_whole_line():
    # 2026-12-13: the model dropped part of a list without writing "...".
    line = (
        "Analytical Problem Solving: Ability to explore unknown datasets, validate retrieval "
        "results and maintain data reliability during migration or archival."
    )
    jd = f"About the role.\n{line}\nOther duties."
    quote = (
        "Analytical Problem Solving: Ability to maintain data reliability during migration "
        "or archival."
    )
    assert locate(jd, quote) is None
    start, end, how = locate(jd, quote, allow={"elided"})
    assert (jd[start:end], how) == (line, "elided")
    # Two gaps, or a changed word, still name nothing.
    assert (
        locate(
            jd,
            "Analytical Problem Solving: Ability to validate retrieval or archival.",
            allow={"elided"},
        )
        is None
    )
    assert (
        locate(
            jd,
            "Analytical Problem Solving: Ability to maintain data quality during "
            "migration or archival.",
            allow={"elided"},
        )
        is None
    )
