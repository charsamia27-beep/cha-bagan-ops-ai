"""Observer / Domain Events (Section 19). Stages and services publish; the audit store, the notifier and
the meta telemetry subscribe. No stage calls the UI or the notifier directly."""


class EventBus:
    def __init__(self):
        self.subs = []

    def subscribe(self, fn, types=None):
        self.subs.append((fn, set(types) if types else None))

    def publish(self, event):
        for fn, types in self.subs:
            if types is None or event["event_type"] in types:
                fn(event)
