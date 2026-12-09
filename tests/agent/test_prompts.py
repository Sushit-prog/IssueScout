"""Tests for user-prompt construction with untrusted-data delimiters."""

from issuescout.agent.prompts import format_user_prompt


def test_real_title_and_body_are_wrapped() -> None:
    prompt = format_user_prompt("Crash on load", "json.load fails when the file is missing")

    # Both fields are fully inside the untrusted-data markers.
    start = prompt.index("<untrusted_issue_data>")
    end = prompt.index("</untrusted_issue_data>")
    assert start < end
    wrapped = prompt[start:end]
    assert "<title>\nCrash on load\n</title>" in wrapped
    assert "<body>\njson.load fails when the file is missing\n</body>" in wrapped
    # Balanced delimiters, one pair each.
    assert prompt.count("<title>") == 1
    assert prompt.count("</title>") == 1
    assert prompt.count("<body>") == 1
    assert prompt.count("</body>") == 1
    # The delimiters delimit, never contain, the data.
    assert "<title>" not in wrapped.split("<title>", 1)[0]


def test_empty_title_has_no_empty_header_or_dangling_delimiter() -> None:
    prompt = format_user_prompt("", "body only")

    # No empty title block and no dangling/opening <title> at all.
    assert "<title>" not in prompt
    assert "</title>" not in prompt
    assert "<title>\n" not in prompt
    # The body is still fully wrapped by the untrusted-data markers.
    start = prompt.index("<untrusted_issue_data>")
    end = prompt.index("</untrusted_issue_data>")
    wrapped = prompt[start:end]
    assert "<body>\nbody only\n</body>" in wrapped
    assert prompt.count("<body>") == 1
    assert prompt.count("</body>") == 1
    assert prompt.count("<untrusted_issue_data>") == 1
    assert prompt.count("</untrusted_issue_data>") == 1
    # No double-newline artifact where an empty title block used to be.
    assert "<untrusted_issue_data>\n<body>" in prompt
