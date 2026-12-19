from __future__ import annotations

import unittest

from muse_sleep_lab.server import LiveHub


class LiveHubTests(unittest.TestCase):
    def test_full_subscriber_queue_keeps_newest_event(self) -> None:
        hub = LiveHub()
        subscriber = hub.subscribe()

        for index in range(100):
            hub.publish({"type": "live", "sequence": index})

        events = [subscriber.get_nowait() for _ in range(100)]
        self.assertEqual([event["sequence"] for event in events], list(range(100)))
        self.assertEqual(events[-1]["sequence"], 99)

        for index in range(100, 200):
            hub.publish({"type": "live", "sequence": index})
        events = [subscriber.get_nowait() for _ in range(100)]
        self.assertEqual(events[0]["sequence"], 100)
        self.assertEqual(events[-1]["sequence"], 199)

    def test_subscribe_replays_current_event(self) -> None:
        hub = LiveHub()
        hub.publish({"type": "recording_status", "status": "recording"})

        subscriber = hub.subscribe()

        self.assertEqual(subscriber.get_nowait(), hub.last_event)


if __name__ == "__main__":
    unittest.main()
