def test_poster_fail_reason_prefers_human_text_over_stack():
    from fanops.post.metrics.common import poster_fail_reason

    assert poster_fail_reason("API access blocked.") == "API access blocked."
    blob = {"cause": {"failure": {"message": "bad_body", "stackTrace": "ApplicationFailure:\n    at x"}}}
    assert poster_fail_reason(blob) == "bad_body"
    assert poster_fail_reason(None, "", {"error": "platform rejected"}) == "platform rejected"
