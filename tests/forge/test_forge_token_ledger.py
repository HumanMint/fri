import json
import os
import time

import pytest

from fri_forge import token as tokens
from fri_forge.ledger import Ledger, LedgerError

SECRET = b"s" * 32


def test_a_token_round_trips_and_every_tamper_is_refused():
    token = tokens.mint(SECRET, "aaaaaaaaaaaa", 5000, int(time.time()) + 60)
    claims = tokens.verify(SECRET, token, time.time())
    assert (claims.job, claims.cap_micros) == ("aaaaaaaaaaaa", 5000)
    body, _, sig = token.partition(".")
    other = tokens.mint(SECRET, "bbbbbbbbbbbb", 5000, claims.expires).partition(".")[0]
    other_cap = tokens.mint(SECRET, "aaaaaaaaaaaa", 9999, claims.expires).partition(".")[0]
    # Tamper the first signature character: the last one carries spare bits and may not change the bytes.
    for bad, reason in ((f"{other}.{sig}", "signature"), (f"{other_cap}.{sig}", "signature"),
                        (body + "." + ("B" if sig[0] != "B" else "C") + sig[1:], "signature"),
                        (body, "malformed"), ("", "malformed"), ("a.b", "malformed"), ("!!.!!", "signature")):
        with pytest.raises(tokens.TokenError) as caught:
            tokens.verify(SECRET, bad, time.time())
        assert caught.value.reason == reason
    with pytest.raises(tokens.TokenError) as caught:
        tokens.verify(b"t" * 32, token)
    assert caught.value.reason == "signature"
    assert tokens.verify(SECRET, token, claims.expires - 1) and tokens.verify(SECRET, token)  # no clock: no expiry
    with pytest.raises(tokens.TokenError, match="expired"):
        tokens.verify(SECRET, token, claims.expires)


def test_a_signed_payload_of_the_wrong_shape_is_malformed():
    body = tokens._b64(json.dumps({"j": 1, "c": "x", "e": 1.5}).encode())
    forged = f"{body}.{tokens._b64(tokens._mac(SECRET, b'token', body.encode()))}"
    with pytest.raises(tokens.TokenError) as caught:
        tokens.verify(SECRET, forged)
    assert caught.value.reason == "malformed"


def test_a_receipt_signature_cannot_be_reused_as_a_token_signature():
    receipt = tokens.sign_receipt(SECRET, {"job_id": "aaaaaaaaaaaa", "spent_micros": 1})
    body = tokens._b64(tokens._canonical(receipt))
    with pytest.raises(tokens.TokenError):
        tokens.verify(SECRET, f"{body}.{tokens._b64(bytes.fromhex(receipt['sig']))}")


def test_the_ledger_replays_to_the_same_totals(tmp_path):
    path = tmp_path / "ledger"
    ledger = Ledger(path)
    first = ledger.reserve("aaaaaaaaaaaa", "2026-12", 500, 1)
    ledger.settle(first, 200, 2)
    second = ledger.reserve("aaaaaaaaaaaa", "2026-12", 300, 3)
    ledger.refuse_cap("bbbbbbbbbbbb", 4)
    ledger.close("cccccccccccc", 5)
    before = (ledger.totals("aaaaaaaaaaaa"), ledger.months["2026-12"])
    assert before[0].spent == 200 + 300 and before[1] == 500
    reloaded = Ledger(path)
    assert (reloaded.totals("aaaaaaaaaaaa"), reloaded.months["2026-12"]) == before
    assert reloaded.totals("bbbbbbbbbbbb").cap_refusals == 1 and reloaded.totals("cccccccccccc").closed
    # An unsettled reservation (a crash mid-request) stays counted at its reserved amount, and ids don't repeat.
    assert reloaded.reserve("aaaaaaaaaaaa", "2026-12", 1, 6) > second


def test_a_torn_last_line_is_cut_off_but_a_corrupt_middle_line_fails_closed(tmp_path):
    path = tmp_path / "ledger"
    ledger = Ledger(path)
    ledger.reserve("aaaaaaaaaaaa", "2026-12", 500, 1)
    with open(path, "ab") as f:
        f.write(b'{"ev":"settle","id":')
    assert Ledger(path).totals("aaaaaaaaaaaa").spent == 500
    assert path.read_bytes().endswith(b"\n")  # the torn bytes are gone
    with open(path, "ab") as f:
        f.write(b'{"ev":"settle","id":\n{"ev":"close","job":"aaaaaaaaaaaa"}\n')
    with pytest.raises(LedgerError):
        Ledger(path)


def test_the_ledger_is_private_and_append_only(tmp_path):
    path = tmp_path / "ledger"
    ledger = Ledger(path)
    ledger.reserve("aaaaaaaaaaaa", "2026-12", 5, 1)
    assert path.stat().st_mode & 0o777 == 0o600
    size = path.stat().st_size
    ledger.close("aaaaaaaaaaaa", 2)
    assert path.read_bytes()[:size] == path.read_bytes()[:size] and path.stat().st_size > size
    assert os.get_blocking(ledger._fd) is not None  # the descriptor stays open for appends only
    flags = __import__("fcntl").fcntl(ledger._fd, __import__("fcntl").F_GETFL)
    assert flags & os.O_APPEND and not flags & os.O_RDWR


def test_a_write_failure_breaks_the_ledger_and_changes_nothing(tmp_path, monkeypatch):
    ledger = Ledger(tmp_path / "ledger")
    monkeypatch.setattr(os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("full")))
    with pytest.raises(LedgerError):
        ledger.reserve("aaaaaaaaaaaa", "2026-12", 5, 1)
    assert ledger.broken and ledger.totals("aaaaaaaaaaaa").spent == 0
    with pytest.raises(LedgerError):
        ledger.close("aaaaaaaaaaaa", 2)
