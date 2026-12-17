from __future__ import annotations

import json
import os
import threading
import time
import uuid
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timezone
from typing import Optional

from app.config import Settings
from app.models.account import AccountRecord, AccountStatus, CreateAccountRequest
from app.services.local_json_store import quarantine_json, staged_private_json, write_private_json


class AccountService:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._lock = threading.RLock()
        self._cached_payload: Optional[dict] = None
        self._cached_version: Optional[tuple[int, ...]] = None
        self._ensure_accounts_file()

    def _ensure_accounts_file(self) -> None:
        if not self._settings.accounts_file.exists():
            self._write_payload({"accounts": []})

    def _read_payload(self) -> dict:
        with self._lock:
            try:
                stat = self._settings.accounts_file.stat()
                version = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
                if self._cached_payload is not None and self._cached_version == version:
                    return deepcopy(self._cached_payload)
                raw = json.loads(self._settings.accounts_file.read_text(encoding="utf-8"))
                if not isinstance(raw, dict) or not isinstance(raw.get("accounts"), list):
                    raise ValueError("Invalid account metadata")
                for item in raw["accounts"]:
                    AccountRecord.model_validate(item)
                revision = raw.get("access_revision", 0)
                if type(revision) is not int or revision < 0:
                    raise ValueError("Invalid access revision")
                if type(raw.get("access_enabled", True)) is not bool:
                    raise ValueError("Invalid access state")
                # 使用读取前的版本；读取期间被替换的文件会在下一次访问时重新校验。
                self._cached_version = version
                self._cached_payload = deepcopy(raw)
                return raw
            except (ValueError, TypeError, FileNotFoundError):
                quarantine_json(self._settings.accounts_file)
                # 损坏时不自动恢复授权；新代次阻止旧采集结果越过恢复边界。
                recovered = {"accounts": [], "access_enabled": False,
                             "access_revision": time.time_ns(), "recovery_required": True}
                self._write_payload(recovered)
                return recovered

    def _read_accounts(self) -> list[AccountRecord]:
        raw = self._read_payload()
        return [AccountRecord.model_validate(item) for item in raw.get("accounts", [])]

    def _write_accounts(self, accounts: list[AccountRecord]) -> None:
        payload = self._read_payload()
        payload["accounts"] = [account.model_dump(mode="json") for account in accounts]
        self._write_payload(payload)

    def _write_payload(self, payload: dict) -> None:
        with self._lock:
            write_private_json(self._settings.accounts_file, payload)
            self._cached_payload = None
            self._cached_version = None

    @property
    def recovery_required(self) -> bool:
        return self._read_payload().get("recovery_required") is True

    def access_state(self) -> tuple[bool, int]:
        with self._lock:
            raw = self._read_payload()
            return raw.get("access_enabled", True) is True, int(raw.get("access_revision", 0))

    def set_access_enabled(self, enabled: bool) -> None:
        while True:
            original = self._read_payload()
            raw = {**original, "access_enabled": enabled, "access_revision": original.get("access_revision", 0) + 1}
            if enabled:
                raw.pop("recovery_required", None)
            with staged_private_json(self._settings.accounts_file, raw) as temporary:
                with self._lock:
                    if self._read_payload() != original:
                        continue
                    os.replace(temporary, self._settings.accounts_file)
                    self._cached_payload = self._cached_version = None
                    return

    def _publish_accounts(self, accounts, original, guard) -> None:
        updated = {**original, "accounts": [item.model_dump(mode="json") for item in accounts]}
        with staged_private_json(self._settings.accounts_file, updated) as temporary:
            # Order is coordinator -> account. Never hold either lock across fsync.
            with guard(), self._lock:
                if self._read_payload() != original:
                    raise RuntimeError("Account metadata changed during sync")
                os.replace(temporary, self._settings.accounts_file)
                self._cached_payload = self._cached_version = None

    def commit_synced_account(
        self, proposed: AccountRecord, revision: int, *, validated: bool = True, guard=nullcontext,
    ) -> Optional[AccountRecord]:
        # 校验接入代次，避免退出后迟到的采集结果重新创建账号。
        with self._lock:
            if self.access_state() != (True, revision):
                return None
            original = self._read_payload()
            accounts = [AccountRecord.model_validate(item) for item in original["accounts"]]
            index = next((i for i, item in enumerate(accounts) if item.account_id == proposed.account_id), None)
            if index is None and proposed.account_id != "acc_local_codex":
                return None
            if proposed.account_id == "acc_local_codex":
                account_id = f"acc_{uuid.uuid4().hex[:8]}"
                proposed = proposed.model_copy(update={
                    "account_id": account_id,
                    "session_storage_path": str(self._settings.runtime_contexts_dir / account_id),
                })
            committed = proposed.model_copy(update={
                "status": AccountStatus.ACTIVE if validated else AccountStatus.PENDING,
                "last_validated_at": datetime.now(timezone.utc) if validated else None,
            })
            if index is None:
                accounts.append(committed)
            else:
                accounts[index] = committed
        self._publish_accounts(accounts, original, guard)
        return committed

    def list_accounts(self) -> list[AccountRecord]:
        with self._lock:
            return self._read_accounts()

    def list_visible_accounts(self, preferred_account_id: Optional[str] = None) -> list[AccountRecord]:
        with self._lock:
            accounts = self._read_accounts()
        return self._select_visible_accounts(accounts, preferred_account_id)

    def preferred_account(self, preferred_account_id: Optional[str] = None) -> Optional[AccountRecord]:
        with self._lock:
            accounts = self._read_accounts()

        visible_accounts = self._select_visible_accounts(accounts, preferred_account_id)
        if not visible_accounts:
            return None

        if preferred_account_id:
            for account in visible_accounts:
                if account.account_id == preferred_account_id:
                    return account

            requested = next((item for item in accounts if item.account_id == preferred_account_id), None)
            if requested is not None:
                for account in visible_accounts:
                    if account.identity_key and account.identity_key == requested.identity_key:
                        return account

        return visible_accounts[0]

    def get_account(self, account_id: str) -> Optional[AccountRecord]:
        with self._lock:
            for account in self._read_accounts():
                if account.account_id == account_id:
                    return account
        return None

    def delete_account(self, account_id: str) -> Optional[AccountRecord]:
        with self._lock:
            accounts = self._read_accounts()
            deleted_account: Optional[AccountRecord] = None
            kept_accounts: list[AccountRecord] = []
            for account in accounts:
                if account.account_id == account_id:
                    deleted_account = account
                    continue
                kept_accounts.append(account)

            if deleted_account is None:
                return None

            self._write_accounts(kept_accounts)
            return deleted_account

    def clear_accounts(self) -> None:
        with self._lock:
            self._write_accounts([])

    def create_account(self, body: CreateAccountRequest) -> AccountRecord:
        with self._lock:
            accounts = self._read_accounts()
            account_id = f"acc_{uuid.uuid4().hex[:8]}"
            session_path = self._settings.runtime_contexts_dir / account_id
            masked_email = self._resolve_masked_email(body, account_id)
            account_alias = self._resolve_account_alias(body, masked_email)
            account = AccountRecord(
                account_id=account_id,
                account_alias=account_alias,
                masked_email=masked_email,
                status=AccountStatus.PENDING,
                session_storage_path=str(session_path),
                created_at=datetime.now(timezone.utc),
            )
            accounts.append(account)
            self._write_accounts(accounts)
            return account

    def _resolve_masked_email(self, body: CreateAccountRequest, account_id: str) -> str:
        masked_email = (body.masked_email or "").strip()
        if masked_email:
            return masked_email
        return f"Signing in {account_id[-4:]}"

    def _resolve_account_alias(self, body: CreateAccountRequest, masked_email: str) -> str:
        alias = (body.account_alias or "").strip()
        if alias:
            return alias
        return masked_email

    def _select_visible_accounts(
        self,
        accounts: list[AccountRecord],
        preferred_account_id: Optional[str] = None,
    ) -> list[AccountRecord]:
        visible_candidates = [account for account in accounts if not self._is_demo_account(account)]
        deduped_by_identity: dict[str, AccountRecord] = {}
        for account in visible_candidates:
            key = account.identity_key or account.account_id
            current = deduped_by_identity.get(key)
            if current is None or self._account_rank(account, preferred_account_id) > self._account_rank(
                current, preferred_account_id
            ):
                deduped_by_identity[key] = account

        visible_accounts = list(deduped_by_identity.values())
        active_accounts = [account for account in visible_accounts if account.status == AccountStatus.ACTIVE]
        if active_accounts:
            visible_accounts = active_accounts

        return sorted(
            visible_accounts,
            key=lambda account: self._account_rank(account, preferred_account_id),
            reverse=True,
        )

    def _is_demo_account(self, account: AccountRecord) -> bool:
        return account.account_id.startswith("acc_demo_")

    def _account_rank(
        self,
        account: AccountRecord,
        preferred_account_id: Optional[str] = None,
    ) -> tuple[int, int, float, float]:
        selected_score = 1 if preferred_account_id and account.account_id == preferred_account_id else 0
        status_score = {
            AccountStatus.ACTIVE: 3,
            AccountStatus.PENDING: 2,
            AccountStatus.EXPIRED: 1,
            AccountStatus.INVALID: 0,
        }[account.status]
        validated_score = account.last_validated_at.timestamp() if account.last_validated_at else 0.0
        created_score = account.created_at.timestamp()
        return (selected_score, status_score, validated_score, created_score)

    def update_account_status(
        self,
        account_id: str,
        status: str,
        update_validation_time: bool = False,
        *, guard=nullcontext,
    ) -> Optional[AccountRecord]:
        with self._lock:
            original = self._read_payload()
            accounts = [AccountRecord.model_validate(item) for item in original["accounts"]]
            updated_account: Optional[AccountRecord] = None
            for index, account in enumerate(accounts):
                if account.account_id != account_id:
                    continue
                updated_account = account.model_copy(
                    update={
                        "status": AccountStatus(status),
                        "last_validated_at": datetime.now(timezone.utc)
                        if update_validation_time
                        else account.last_validated_at,
                    }
                )
                accounts[index] = updated_account
                break

            if updated_account is None:
                return None

            if guard is nullcontext:
                self._write_accounts(accounts)
                return updated_account
        self._publish_accounts(accounts, original, guard)
        return updated_account

    def update_account_identity(self, account_id: str, masked_email: str) -> Optional[AccountRecord]:
        normalized_email = masked_email.strip()
        if not normalized_email:
            return None

        with self._lock:
            accounts = self._read_accounts()
            updated_account: Optional[AccountRecord] = None
            for index, account in enumerate(accounts):
                if account.account_id != account_id:
                    continue
                updated_account = account.model_copy(
                    update={
                        "account_alias": normalized_email,
                        "masked_email": normalized_email,
                        "identity_key": None,
                    }
                )
                accounts[index] = updated_account
                break

            if updated_account is None:
                return None

            self._write_accounts(accounts)
            return updated_account
