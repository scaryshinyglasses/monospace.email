"""Account sign-in + verification shared by the CLI wizard and the TUI wizard."""

from __future__ import annotations

from typing import Callable

from monospace.core import config, paths, secrets
from monospace.core.auth import gmail, outlook, tokens
from monospace.core.config import Account, Config
from monospace.core.gmail_mcp import GmailMcpSession
from monospace.core.gmail_mcp_mime import resolve_endpoint
from monospace.core.imap import ImapSession
from monospace.core.store import Store
from monospace.core.sync import detect_roles


def oauth_available(cfg: Config, provider: str) -> bool:
    if provider == "gmail":
        return bool(cfg.oauth.google_client_id)
    if provider == "outlook":
        return bool(cfg.oauth.microsoft_client_id)
    return False


def store_password(acct: Account, password: str) -> None:
    secrets.get_store().set(secrets.key(acct.name, "password"), password)
    tokens.forget(acct.name)


def gmail_flow(cfg: Config, acct: Account) -> gmail.GmailFlow:
    return gmail.GmailFlow(
        cfg.oauth.google_client_id, cfg.oauth.google_client_secret, acct.email,
        scopes=gmail.scopes_for(acct.transport),
    )


def save_gmail_tokens(acct: Account, ts: gmail.TokenSet) -> None:
    secrets.get_store().set(secrets.key(acct.name, "gmail_refresh"), ts.refresh_token)
    tokens.remember_access_token(acct.name, ts.access_token, ts.expires_at)


def outlook_login(cfg: Config, acct: Account, say: Callable[[str], None]) -> None:
    res = outlook.device_login(cfg.oauth.microsoft_client_id, cfg.oauth.microsoft_tenant, say)
    secrets.get_store().set(secrets.key(acct.name, "msal_cache"), res.cache_blob)
    tokens.remember_access_token(acct.name, res.access_token, res.expires_at)
    if res.username and not acct.username and res.username.lower() != acct.email.lower():
        acct.username = res.username


def verify(cfg: Config, acct: Account) -> dict:
    """Verify account connectivity (Gmail MCP or IMAP), learn special folders, return report."""
    cred = tokens.resolve(acct, cfg.oauth)
    if acct.transport == "gmail_mcp":
        endpoint = resolve_endpoint(acct, "human")
        with GmailMcpSession(acct, cred, endpoint=endpoint, timeout=20) as sess:
            report = sess.verify()
        for role, name in report["roles"].items():
            acct.folders.setdefault(role, name)
        return report
    with ImapSession(acct, cred, timeout=20) as sess:
        roles = detect_roles(sess)
        count = len(sess.folders())
    for role, name in roles.items():
        acct.folders.setdefault(role, name)
    return {"folders": count, "roles": roles}


def prepare_migrate_gmail_mcp(acct: Account) -> Account:
    """Transition a legacy Gmail IMAP account to Gmail MCP (caller must re-authenticate)."""
    if acct.provider != "gmail":
        raise ValueError(f"account {acct.name!r} has provider {acct.provider!r}; only Gmail supports gmail_mcp")
    acct.transport = "gmail_mcp"
    acct.auth = "gmail_oauth"
    acct.folders = {k: v for k, v in acct.folders.items() if not v.startswith("[Gmail]/")}
    tokens.forget(acct.name)
    return acct


def reset_account_cache(account_name: str, store: Store | None = None) -> None:
    """Clear cached folders/messages for an account (used when switching transports)."""
    own = store is None
    st = store or Store(paths.cache_db())
    try:
        st.prune_folders(account_name, set())
    finally:
        if own:
            st.close()


def forget_secrets(name: str) -> None:
    store = secrets.get_store()
    for kind in ("password", "gmail_refresh", "msal_cache"):
        store.delete(secrets.key(name, kind))
    tokens.forget(name)


def save(cfg: Config, acct: Account) -> None:
    cfg.upsert(acct)
    config.save(cfg)
