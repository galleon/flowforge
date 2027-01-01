import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from transcription import _parse_json, _response_text


def test_parse_json_accepts_fenced_json():
    value = _parse_json('```json\n{"language":"fr","segments":[],"text":""}\n```')
    assert value["language"] == "fr"


def test_response_text_supports_responses_api_output():
    payload = {"output": [{"content": [{"type": "output_text", "text": '{"text":"ok"}'}]}]}
    assert _response_text(payload) == '{"text":"ok"}'
