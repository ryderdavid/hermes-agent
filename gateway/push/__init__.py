"""Push: tell the owner's devices that a self-build run needs them (``docs/push-protocol.md``).

A message carries no notification text, only "sync now": the app reads the truth from the gateway.
Off unless ``push.fcm.service_account`` is configured.
"""
