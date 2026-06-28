from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from src.tracing.logger import get_logger

log = get_logger(component="jira_client")

_DEAD_LETTER_DIR = Path("/tmp/raptor-ai-agent/dead_letters")


class JiraClient:
    """Jira Server/Data Center REST API v2 client.

    Auth: Personal Access Token (Bearer).  Compatible with Cisco's
    on-prem Jira at jira-eng-rtp3.cisco.com.
    """

    def __init__(self, base_url: str, email: str, api_token: str) -> None:
        self._base_url = base_url.rstrip("/")
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {api_token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            }
        )

    def search_tickets(
        self,
        jql: str,
        max_results: int = 20,
        fields: str = "summary,description,priority,status,labels,assignee,components,issuetype",
    ) -> list[dict[str, Any]]:
        url = f"{self._base_url}/rest/api/2/search"
        payload = {"jql": jql, "maxResults": max_results, "fields": fields.split(",")}
        resp = self._session.post(url, json=payload, timeout=30)
        resp.raise_for_status()
        issues = resp.json().get("issues", [])
        log.info("jira_search_complete", jql=jql, count=len(issues))
        return issues

    def get_ticket(self, ticket_key: str) -> dict[str, Any]:
        url = f"{self._base_url}/rest/api/2/issue/{ticket_key}"
        resp = self._session.get(url, timeout=30)
        resp.raise_for_status()
        return resp.json()

    def get_comments(self, ticket_key: str) -> list[dict[str, Any]]:
        """Fetch all comments on a ticket, newest first."""
        url = f"{self._base_url}/rest/api/2/issue/{ticket_key}/comment"
        resp = self._session.get(url, params={"orderBy": "-created"}, timeout=30)
        resp.raise_for_status()
        comments = resp.json().get("comments", [])
        log.info("jira_comments_fetched", ticket=ticket_key, count=len(comments))
        return comments

    def add_comment(self, ticket_key: str, body: str) -> None:
        build_url = os.environ.get("BUILD_URL", "")
        if build_url:
            body += f"\n\n[Jenkins logs|{build_url}console]"
        url = f"{self._base_url}/rest/api/2/issue/{ticket_key}/comment"
        payload = {"body": body}
        resp = self._session.post(url, json=payload, timeout=30)
        resp.raise_for_status()
        log.info("jira_comment_added", ticket=ticket_key)

    def transition_ticket(
        self,
        ticket_key: str,
        transition_name: str,
        max_retries: int = 3,
        verify: bool = True,
    ) -> bool:
        """Transition a ticket with retry, verification, and dead-letter safety.

        Returns True if the transition succeeded and was verified.
        """
        last_error: str = ""
        for attempt in range(1, max_retries + 1):
            try:
                ok = self._attempt_transition(ticket_key, transition_name)
                if not ok:
                    return False

                if verify and not self._verify_status(ticket_key, transition_name):
                    last_error = "Transition API succeeded but status did not change"
                    log.warning(
                        "jira_transition_verify_failed",
                        ticket=ticket_key,
                        attempt=attempt,
                        target=transition_name,
                    )
                    time.sleep(2 ** attempt)
                    continue

                return True
            except Exception as exc:
                last_error = str(exc)
                log.warning(
                    "jira_transition_attempt_failed",
                    ticket=ticket_key,
                    target=transition_name,
                    attempt=attempt,
                    error=last_error,
                )
                if attempt < max_retries:
                    time.sleep(2 ** attempt)

        self._write_dead_letter(ticket_key, transition_name, last_error)
        self._best_effort_comment(
            ticket_key,
            f"⚠ AI Agent failed to transition ticket to '{transition_name}' "
            f"after {max_retries} attempts. Manual intervention needed.\n"
            f"Error: {last_error}",
        )
        return False

    def get_epic_context(
        self, ticket_key: str, epic_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Fetch the parent epic and sibling tickets for context enrichment.

        ``epic_config`` is read from ``default.yaml`` ``epic:`` section and
        provides the Jira field names and limits. Falls back to safe defaults
        if not provided.

        Returns a dict with ``epic_key``, ``epic_summary``, and a list of
        ``siblings`` (key + summary + status).  Returns an empty dict if
        the ticket has no epic link.
        """
        cfg = epic_config or {}
        epic_link_field = cfg.get("epic_link_field", "customfield_10008")
        epic_link_jql = cfg.get("epic_link_jql_field", "Epic Link")
        max_siblings = cfg.get("sibling_max_results", 10)
        sibling_statuses = cfg.get("sibling_statuses", ["Done", "QA", "In Progress"])

        try:
            issue = self.get_ticket(ticket_key)
            fields = issue.get("fields", {})

            epic_field = fields.get("epic")
            if isinstance(epic_field, dict):
                epic_key = epic_field.get("key") or fields.get(epic_link_field)
            else:
                epic_key = fields.get(epic_link_field)

            if not epic_key:
                log.info("epic_context_no_epic", ticket=ticket_key)
                return {}

            epic = self.get_ticket(epic_key)
            epic_summary = epic.get("fields", {}).get("summary", "")

            status_list = ", ".join(f'"{s}"' for s in sibling_statuses)
            jql = (
                f'"{epic_link_jql}" = {epic_key} AND key != {ticket_key} '
                f"AND status in ({status_list}) ORDER BY status ASC"
            )
            siblings = self.search_tickets(
                jql=jql,
                max_results=max_siblings,
                fields="summary,status",
            )

            sibling_list = []
            for s in siblings:
                s_fields = s.get("fields", {})
                sibling_list.append({
                    "key": s.get("key", ""),
                    "summary": s_fields.get("summary", ""),
                    "status": s_fields.get("status", {}).get("name", ""),
                })

            log.info(
                "epic_context_loaded",
                ticket=ticket_key,
                epic_key=epic_key,
                sibling_count=len(sibling_list),
            )
            return {
                "epic_key": epic_key,
                "epic_summary": epic_summary,
                "siblings": sibling_list,
            }
        except Exception as exc:
            log.warning("epic_context_failed", ticket=ticket_key, error=str(exc))
            return {}

    def get_status(self, ticket_key: str) -> str:
        """Return the current status name of a ticket."""
        url = f"{self._base_url}/rest/api/2/issue/{ticket_key}?fields=status"
        resp = self._session.get(url, timeout=15)
        resp.raise_for_status()
        return resp.json()["fields"]["status"]["name"]

    def _attempt_transition(self, ticket_key: str, transition_name: str) -> bool:
        transitions = self._get_transitions(ticket_key)
        match = next(
            (t for t in transitions if t["name"].lower() == transition_name.lower()),
            None,
        )
        if not match:
            available = [t["name"] for t in transitions]
            log.warning(
                "jira_transition_not_found",
                ticket=ticket_key,
                requested=transition_name,
                available=available,
            )
            return False

        url = f"{self._base_url}/rest/api/2/issue/{ticket_key}/transitions"
        resp = self._session.post(
            url, json={"transition": {"id": match["id"]}}, timeout=30
        )
        resp.raise_for_status()
        log.info(
            "jira_transition_done",
            ticket=ticket_key,
            transition=transition_name,
        )
        return True

    def _verify_status(self, ticket_key: str, expected_status: str) -> bool:
        try:
            actual = self.get_status(ticket_key)
            return actual.lower() == expected_status.lower()
        except Exception:
            return False

    @staticmethod
    def _write_dead_letter(
        ticket_key: str, transition_name: str, error: str
    ) -> None:
        try:
            _DEAD_LETTER_DIR.mkdir(parents=True, exist_ok=True)
            entry = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "ticket": ticket_key,
                "intended_transition": transition_name,
                "error": error,
            }
            path = _DEAD_LETTER_DIR / f"{ticket_key}.json"
            with open(path, "a") as f:
                f.write(json.dumps(entry) + "\n")
            log.error(
                "jira_dead_letter_written",
                ticket=ticket_key,
                path=str(path),
            )
        except Exception as exc:
            log.error("dead_letter_write_failed", error=str(exc))

    def _best_effort_comment(self, ticket_key: str, body: str) -> None:
        try:
            self.add_comment(ticket_key, body)
        except Exception:
            log.warning("best_effort_comment_failed", ticket=ticket_key)

    def _get_transitions(self, ticket_key: str) -> list[dict[str, Any]]:
        url = f"{self._base_url}/rest/api/2/issue/{ticket_key}/transitions"
        resp = self._session.get(url, timeout=30)
        resp.raise_for_status()
        return resp.json().get("transitions", [])
