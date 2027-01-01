from ranker import _json, _text


def test_ranker_parses_fenced_json():
    assert _json('```json\n{"scores": []}\n```') == {"scores": []}


def test_ranker_reads_responses_output_text():
    payload = {"output": [{"content": [{"type": "output_text", "text": '{"scores": []}'}]}]}
    assert _text(payload) == '{"scores": []}'
