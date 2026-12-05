"""Static checks on LLMWorker nginx mTLS / attestation config."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CONF = ROOT / "Docker Extras" / "LLMWorker" / "nginx" / "conf.d" / "ollama.conf"


def test_ollama_conf_requires_mtls_and_attestation():
    text = CONF.read_text(encoding="utf-8")
    assert "ssl_client_certificate /certs/clients/ca.crt" in text
    assert "ssl_verify_client optional" in text
    assert "location = /fleet/attestation" in text
    assert "location = /healthz" in text
    assert "$ssl_client_verify != SUCCESS" in text
