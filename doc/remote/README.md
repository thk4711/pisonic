# Pi-side remote interface

The appliance owns the remote-control API, scene generation and volatile asset
publication. Their contracts are documented here:

- [Control protocol](remote-protocol.md)
- [Rendering architecture](rendering.md)
- [Shared scenes](esp32-remote-scenes.md)
- [Scene and asset transport](esp32-remote-transport.md)

These are the authoritative Pi-side contracts. The standalone controller repository
includes reference copies for firmware development; keep them aligned when changing
the wire protocol.

ESP32 firmware, builder guides, wiring, tooling and CI now live in the separate
**pisonic-remote** repository, not in the Pi application or Buildroot image.
In the sibling checkout layout, its documentation is at

```text
../pisonic-remote/doc/README.md
```

No controller checkout or ESP-IDF SDK is needed to build or test this appliance.

[Appliance documentation](../README.md)
