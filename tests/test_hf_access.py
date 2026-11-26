"""A Hugging Face token that cannot push is refused before hashing, terms or fee, with a clear reason."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from unidroid_cli import hfrepo
from unidroid_cli.commands import submission
from unidroid_cli.http import ApiError


def _whoami(monkeypatch: pytest.MonkeyPatch, who: dict) -> None:
    class FakeApi:
        def __init__(self, token=None):
            pass

        def whoami(self):
            return who

    import huggingface_hub

    monkeypatch.setattr(huggingface_hub, "HfApi", FakeApi)


def _user(name="alice", orgs=(), role="write", fine=None) -> dict:
    token = {"role": role}
    if fine is not None:
        token["fineGrained"] = fine
    return {"name": name, "orgs": [dict(o) for o in orgs], "auth": {"accessToken": token}}


def test_own_namespace_is_allowed(monkeypatch: pytest.MonkeyPatch):
    _whoami(monkeypatch, _user())
    hfrepo.check_can_push("alice/weights", "tok")


def test_org_member_is_allowed(monkeypatch: pytest.MonkeyPatch):
    _whoami(monkeypatch, _user(orgs=[{"name": "droidop", "roleInOrg": "write"}]))
    hfrepo.check_can_push("droidop/weights", "tok")


def test_other_namespace_is_refused_with_who_the_token_is(monkeypatch: pytest.MonkeyPatch):
    _whoami(monkeypatch, _user())
    with pytest.raises(hfrepo.HfRepoError) as err:
        hfrepo.check_can_push("droidop/weights", "tok")
    assert "'droidop'" in str(err.value) and "'alice'" in str(err.value) and "--skip-upload" in str(err.value)


def test_read_only_org_member_is_refused(monkeypatch: pytest.MonkeyPatch):
    _whoami(monkeypatch, _user(orgs=[{"name": "droidop", "roleInOrg": "read"}]))
    with pytest.raises(hfrepo.HfRepoError, match="read-only member"):
        hfrepo.check_can_push("droidop/weights", "tok")


def test_read_token_is_refused(monkeypatch: pytest.MonkeyPatch):
    _whoami(monkeypatch, _user(role="read"))
    with pytest.raises(hfrepo.HfRepoError, match="read-only"):
        hfrepo.check_can_push("alice/weights", "tok")


def test_fine_grained_token_needs_write_on_the_namespace(monkeypatch: pytest.MonkeyPatch):
    org = [{"name": "droidop", "roleInOrg": "write"}]
    only_read = {"scoped": [{"entity": {"name": "droidop"}, "permissions": ["repo.content.read"]}]}
    _whoami(monkeypatch, _user(orgs=org, role="fineGrained", fine=only_read))
    with pytest.raises(hfrepo.HfRepoError, match="repo.write"):
        hfrepo.check_can_push("droidop/weights", "tok")
    can_write = {"scoped": [{"entity": {"name": "droidop"}, "permissions": ["repo.write"]}]}
    _whoami(monkeypatch, _user(orgs=org, role="fineGrained", fine=can_write))
    hfrepo.check_can_push("droidop/weights", "tok")


def test_unreachable_hub_does_not_block(monkeypatch: pytest.MonkeyPatch):
    class Down:
        def __init__(self, token=None):
            pass

        def whoami(self):
            raise ConnectionError("offline")

    import huggingface_hub

    monkeypatch.setattr(huggingface_hub, "HfApi", Down)
    hfrepo.check_can_push("droidop/weights", "tok")


def test_submit_checks_the_token_before_hashing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setattr(hfrepo, "local_token", lambda explicit=None: "tok")

    def refuse(repo, token, source=None):
        raise hfrepo.HfRepoError("this Hugging Face token cannot write to 'droidop'")

    def hashed(*args, **kwargs):
        raise AssertionError("weights were hashed before the token was checked")

    monkeypatch.setattr(hfrepo, "check_can_push", refuse)
    monkeypatch.setattr(submission, "_refresh_hashes", hashed)
    with pytest.raises(ApiError, match="cannot write to 'droidop'"):
        submission._submit_bundle(None, {"id": "c"}, tmp_path, "droidop/w", "main", skip_upload=False,
                                  write_hashes=False, private=True, signer=None, yes=True)


def test_submit_without_a_token_says_what_to_do(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setattr(hfrepo, "local_token", lambda explicit=None: None)
    with pytest.raises(ApiError, match="--hf-token"):
        submission._submit_bundle(None, {"id": "c"}, tmp_path, "a/b", "main", skip_upload=False,
                                  write_hashes=False, private=True, signer=None, yes=True)


def test_skip_upload_needs_no_write_check(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setattr(hfrepo, "local_token", lambda explicit=None: None)

    def never(*args, **kwargs):
        raise AssertionError("write access was checked although nothing is pushed")

    monkeypatch.setattr(hfrepo, "check_can_push", never)
    stub = SimpleNamespace(config={}, local={}, bundle=[], agent_text="")
    monkeypatch.setattr(submission, "_refresh_hashes", lambda path, write: stub)

    class Stop(Exception):
        pass

    def stop(*args, **kwargs):
        raise Stop

    monkeypatch.setattr(submission, "_terms_and_fee", stop)
    with pytest.raises(Stop):
        submission._submit_bundle(None, {"id": "c"}, tmp_path, "a/b", "main", skip_upload=True,
                                  write_hashes=False, private=True, signer=None, yes=True)


def test_403_on_upload_explains_the_namespace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    class Forbidden(Exception):
        response = SimpleNamespace(status_code=403)

    class FakeApi:
        def __init__(self, token=None):
            pass

        def create_repo(self, *args, **kwargs):
            raise Forbidden("403 Forbidden: You don't have the rights to create a model under the namespace")

    import huggingface_hub

    monkeypatch.setattr(huggingface_hub, "HfApi", FakeApi)
    with pytest.raises(hfrepo.HfRepoError) as err:
        hfrepo.push_weights("droidop/w", {}, "tok")
    assert "cannot write to 'droidop'" in str(err.value) and "403 Forbidden" in str(err.value)
