"""PERSON 4 - Notification port adapters.

StoreNotifier records every notification (who, what, why) in the shared store - the demo "pager".
WebhookNotifier additionally POSTs to a Slack/Discord-compatible webhook if NOTIFY_WEBHOOK_URL is set.
In worker mode notifications go through the transactional outbox, so they are never lost or duplicated.
"""
import json
import os
import time
import urllib.request

from chabagan.core.ports import NotificationPort


class StoreNotifier(NotificationPort):
    name = "store"

    def __init__(self, store):
        self.store = store

    def notify(self, to, subject, body, incident_id=None):
        key = f"{incident_id}:{subject}:{to}"
        if self.store.get_doc("notification", key):
            return {"replayed": True, "key": key}
        n = {"key": key, "to": to, "subject": subject, "body": body, "incident": incident_id, "at": time.time(),
             "channel": self.name}
        self.store.put_doc("notification", key, n)
        return n


class WebhookNotifier(StoreNotifier):
    name = "webhook"

    def __init__(self, store, url):
        super().__init__(store)
        self.url = url

    def notify(self, to, subject, body, incident_id=None):
        n = super().notify(to, subject, body, incident_id)
        if n.get("replayed"):
            return n
        try:
            req = urllib.request.Request(self.url, data=json.dumps({"text": f"[{incident_id}] {subject} -> {to}: {body}"}).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=3).read()
            n["delivered"] = True
        except Exception as e:
            n["delivered"] = False
            n["error"] = str(e)[:120]
        return n


def build_notifier(store):
    url = os.environ.get("NOTIFY_WEBHOOK_URL")
    return WebhookNotifier(store, url) if url else StoreNotifier(store)
