"""One user-local WinCred generic record. Never enumerate the vault."""

import ctypes as ct
import hashlib
import json
import os
import re
import uuid
from ctypes import wintypes as w
from dataclasses import dataclass

from policy import BASE, Disconnected, SafetyError, require

NAME = "DayTraderCheckout/AlpacaPaper/v1"
FLAG = BASE / "state" / "paper-profile"
GENERIC = 1
LOCAL_MACHINE = 2


@dataclass(slots=True, repr=False)
class PaperIdentity:
    account: str
    key: str
    secret: str

    def __reduce_ex__(self, protocol):
        raise TypeError("Vault identity cannot be serialized")

    def clear(self):
        self.key = self.secret = ""


def binding(account):
    return hashlib.sha256(str(uuid.UUID(str(account))).encode()).hexdigest()


class Credential(ct.Structure):
    _fields_ = [
        ("Flags", w.DWORD),
        ("Type", w.DWORD),
        ("TargetName", w.LPWSTR),
        ("Comment", w.LPWSTR),
        ("LastWritten", w.FILETIME),
        ("CredentialBlobSize", w.DWORD),
        ("CredentialBlob", ct.POINTER(w.BYTE)),
        ("Persist", w.DWORD),
        ("AttributeCount", w.DWORD),
        ("Attributes", ct.c_void_p),
        ("TargetAlias", w.LPWSTR),
        ("UserName", w.LPWSTR),
    ]


def api():
    if os.name != "nt":
        raise Disconnected("Windows credential provider required")
    dll = ct.WinDLL("advapi32.dll", use_last_error=True, winmode=0x800)
    ptr = ct.POINTER(Credential)
    for func, params, ret in [
        (dll.CredWriteW, [ptr, w.DWORD], w.BOOL),
        (dll.CredReadW, [w.LPCWSTR, w.DWORD, w.DWORD, ct.POINTER(ptr)], w.BOOL),
        (dll.CredDeleteW, [w.LPCWSTR, w.DWORD, w.DWORD], w.BOOL),
        (dll.CredFree, [ct.c_void_p], None),
    ]:
        func.argtypes = params
        func.restype = ret
    return dll


def valid(value):
    return (
        type(value) is str
        and 0 < len(value) <= 512
        and value.isascii()
        and value.isprintable()
        and not any(c.isspace() for c in value)
    )


def write_verified(identity):
    require(
        re.fullmatch("[a-f0-9]{64}", identity.account)
        and valid(identity.key)
        and valid(identity.secret),
        "Invalid paper profile",
    )
    dll = api()
    data = bytearray(
        json.dumps(
            ["paper-v1", identity.account, identity.key, identity.secret], separators=(",", ":")
        ),
        "utf8",
    )
    try:
        require(len(data) <= 2560, "Credential too large")
        buf = (w.BYTE * len(data)).from_buffer(data)
        record = Credential(
            Type=GENERIC,
            TargetName=NAME,
            UserName="Alpaca paper only",
            Persist=LOCAL_MACHINE,
            CredentialBlobSize=len(data),
            CredentialBlob=buf,
        )
        require(dll.CredWriteW(ct.byref(record), 0), "Credential Manager write failed")
    finally:
        data[:] = b"\0" * len(data)


def read_paper():
    dll = api()
    ptr = ct.POINTER(Credential)()
    if not dll.CredReadW(NAME, GENERIC, 0, ct.byref(ptr)):
        raise Disconnected("Paper profile unavailable")
    try:
        rec = ptr.contents
        n = rec.CredentialBlobSize
        require(
            rec.Type == GENERIC
            and rec.TargetName == NAME
            and rec.Persist == LOCAL_MACHINE
            and 0 < n <= 2560,
            "Unexpected paper record",
        )
        version, acct, key, secret = json.loads(ct.string_at(rec.CredentialBlob, n))
        require(
            version == "paper-v1"
            and re.fullmatch("[a-f0-9]{64}", acct)
            and valid(key)
            and valid(secret),
            "Invalid paper record",
        )
        return PaperIdentity(acct, key, secret)
    finally:
        if ptr.contents.CredentialBlob and 0 < ptr.contents.CredentialBlobSize <= 2560:
            ct.memset(ptr.contents.CredentialBlob, 0, ptr.contents.CredentialBlobSize)
        dll.CredFree(ptr)


def store(account, key, secret):
    # Caller has already completed the five paper reads. Confirm OS round trip
    # before signalling readiness. The marker contains no identifiers or keys.
    from journal import Journal

    db = Journal(BASE / "state" / "forward.sqlite3", "forward")
    ident = PaperIdentity(account, key, secret)
    try:
        from placement import location

        location(db)
        require(
            db.get("mode", "off") == "off"
            and db.get("armed") != "1"
            and not db.holdings()
            and db.get("worker") != "running",
            "Stop first",
        )
        require(db.get("account_binding", account) == account, "Different strategy account")
        write_verified(ident)
        saved = read_paper()
        try:
            require(saved == ident, "Credential Manager round trip failed")
        finally:
            saved.clear()
        db.set("validated", "0")
        db.set("profile_version", str(int(db.get("profile_version", "0")) + 1))
        FLAG.write_text("paper-v1\n", encoding="ascii")
    finally:
        ident.clear()
        db.close()


def forget(db):
    require(
        db.get("mode", "off") == "off"
        and db.get("armed") != "1"
        and not db.holdings()
        and db.get("worker") != "running",
        "Stop and shut down the worker first",
    )
    require(
        not any(
            r["status"] not in ("canceled", "filled", "rejected", "expired") for r in db.intents()
        ),
        "Unresolved order",
    )
    dll = api()
    if not dll.CredDeleteW(NAME, GENERIC, 0) and ct.get_last_error() != 1168:
        raise SafetyError("Unable to remove local profile")
    FLAG.unlink(missing_ok=True)
    db.set("validated", "0")
