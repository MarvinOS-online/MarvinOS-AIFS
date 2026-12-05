"""Tests for LLMWorker deploy zip + skip rules."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from marvinos_common import llmworker


def test_build_deploy_zip_includes_compose_excludes_private_key(tmp_path: Path):
    tree = tmp_path / "LLMWorker"
    (tree / "nginx" / "conf.d").mkdir(parents=True)
    (tree / "scripts").mkdir()
    (tree / "certs" / "clients").mkdir(parents=True)
    (tree / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (tree / "README.md").write_text("hi\n", encoding="utf-8")
    (tree / "DEPLOY.md").write_text("deploy\n", encoding="utf-8")
    (tree / "scripts" / "nginx-entrypoint.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (tree / "nginx" / "nginx.conf").write_text("events{}\n", encoding="utf-8")
    (tree / "nginx" / "conf.d" / "ollama.conf").write_text("server{}\n", encoding="utf-8")
    (tree / "certs" / "private.key").write_text("SECRET\n", encoding="utf-8")
    (tree / "certs" / "clients" / "ca.crt").write_text("CA\n", encoding="utf-8")

    ca_dir = tmp_path / "ca"
    ca_dir.mkdir()
    (ca_dir / "ca.crt").write_text("FLEET-CA\n", encoding="utf-8")
    (ca_dir / "ca.key").write_text("CAKEY\n", encoding="utf-8")

    raw = llmworker.build_deploy_zip(tree=tree, ca_dir=ca_dir)
    zf = zipfile.ZipFile(io.BytesIO(raw))
    names = set(zf.namelist())
    assert "LLMWorker/docker-compose.yml" in names
    assert "LLMWorker/certs/clients/ca.crt" in names
    # Injected fleet CA wins / is present
    assert b"FLEET-CA" in zf.read("LLMWorker/certs/clients/ca.crt")
    assert not any(n.endswith("private.key") for n in names)
    assert not any(n.endswith("ca.key") for n in names)


def test_should_skip_private_keys():
    assert llmworker._should_skip("certs/private.key") is True
    assert llmworker._should_skip("certs/clients/ca.crt") is False
    assert llmworker._should_skip("docker-compose.yml") is False


def test_llmworker_tree_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("MARVINOS_LLMWORKER_TREE", str(tmp_path))
    assert llmworker.llmworker_tree() == tmp_path
