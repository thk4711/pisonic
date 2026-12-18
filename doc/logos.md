# Station logos: how they're rendered, customized, and added

This document explains how PiSonic turns a preset station's logo into the art
on the SPI display, what you can customize, and how to prepare and add your own
logos. For the station list itself (URLs, button order) see
[`stations.md`](stations.md); for the licensing/provenance of the *vendored*
logos and their checksums see [`assets.md`](assets.md).

## Where logos live

Preset station logos are ordinary image files under
[`lib/mpd_service/logos/`](../lib/mpd_service/logos/). Each preset in
[`lib/mpd_service/stations.conf`](../lib/mpd_service/stations.conf) references one
by filename:

```ini
[MDR AKTUELL]
url  = http://mdr-284340-0.cast.mdr.de/mdr/284340/0/mp3/high/stream.mp3
logo = MDR_AKTUELL.png          ; resolved under lib/mpd_service/logos/
name = MDR Aktuell
```

The whole `lib/` tree (fonts and logos included) is copied onto the Buildroot
appliance image as-is, so on a running radio the logos live at
`/opt/pisonic/lib/mpd_service/logos/`. **Nothing is fetched from
the internet at runtime** — the display always reads the logo from local disk.

The web station editor can also upload PNG or JPEG logos. It converts them to
PNG, proportionally scales them down to 512×512 or smaller, and saves them in
`/etc/radio/logos/` under a cleaned version of the uploaded file name (e.g.
`MDR JUMP Logo.png` → `mdr-jump-logo.png`), so the Logo dropdown stays legible.
That managed directory takes precedence over the shipped directory and its files
appear in the Logo dropdown.

## How a logo becomes screen art

A station logo appears in **radio mode** — i.e. when an internet-radio (MPD)
station is playing. Its image is scaled to the **full screen width**, preserving
its aspect ratio without cropping the sides, and centred vertically on the
whole panel. Any space above and below is filled with a logo-colored backdrop.
A square logo becomes 240×240 on the rectangular 240×280 ST7789, leaving 20px
of backdrop above and below; on the round 240×240 GC9A01 it fills the square
frame. Logos extend behind the status and metadata text rather than being
restricted to the gap between them. Radio still uses `art_mode="radio"`
to interpret stream metadata; Spotify/AirPlay use `cover` mode (chosen per source
in [`radio.py`](../radio.py); `art_mode` is deliberately *not* themeable).

The path from `stations.conf` to pixels:

1. **Resolve the file.** `MPDService.get_metadata()`
   ([`lib/mpd_service/mpd_service.py`](../lib/mpd_service/mpd_service.py)) turns
   the `logo=` filename into an absolute path
   (`…/lib/mpd_service/logos/<logo>`) and reports it as the track's cover.
2. **Pick the art treatment.** `Radio.update_metadata()` in `radio.py` tags MPD
   playback with `art_mode="radio"` and forwards the path to the display.
3. **Compose the frame.** `DisplayController`
   ([`lib/display/display_control.py`](../lib/display/display_control.py))
   builds a cached "art layer":
   - `_open_cover()` loads the logo as RGBA (a missing/unreadable file degrades
     gracefully — see the fallback below).
   - `_radio_backdrop()` samples the logo's dominant
     colour over its opaque pixels and paints a full-screen vertical gradient,
     softened with a blurred copy of the logo.
   - `_scale_logo_to_width()` scales the logo to the **panel width** and pastes
     it over that backdrop, centred vertically and using its own alpha. The
     backdrop remains visible above/below shorter logos and in transparent areas.
     Tall logos are cropped vertically if necessary; their sides are not cropped.
     Spotify/AirPlay album covers still use `_fit_cover()` to fill and centrally
     crop to the whole panel, unchanged.
   - Darkened top/bottom "scrim" bands keep the text legible on the rectangular
     panel. The round panel instead uses adaptive text shadows without bars.
     Text positions, scrolling, and artwork crossfades are unchanged.

### Why the backdrop is derived from the logo — and kept darker than it

Station logos and generated fallback tiles use a branded backdrop.
Because its colour is **sampled from the logo itself**, a naive
gradient at the same brightness as the logo makes the logo melt into the
background — most station logos are bright, so a bright wash around a bright tile
has almost no edge contrast. PiSonic therefore builds the backdrop
**deliberately darker than the (usually bright) logo**, so the art stands out.
Width-fitted logos reveal this backdrop above/below and through transparency.
This is tunable (see
[Customizing the backdrop](#customizing-the-backdrop-via-ui)).

## Preparing a good logo

The display scales each logo to the panel width, so the
following renders best:

- **Format:** PNG (RGBA). A JPEG works too — the app converts to RGBA on load —
  but the `logo=` filename should still match the file you drop in.
- **Shape/size:** **square-ish and no larger than ~512×512.** The shipped logos
  are 512×512; that is a good template. Small logos are upscaled to fill the
  screen width, so start from something reasonably crisp. Square logos keep
  their full image on the rectangular panel. **Keep important lettering and
  symbols away from the edges:** tall logos may lose their top/bottom to
  cropping, the round bezel hides the corners, and text overlays the lower art.
- **Background — this is the contrast lever:** an **opaque, solid brand-colour
  tile** (like the Deutschlandfunk and MDR tiles that ship) reads best, because
  the tile carries its own internal contrast (e.g. white lettering on a colour
  block). A **transparent wordmark** (just the letters, transparent around them)
  can be harder to read: the backdrop is sampled from those same letter pixels,
  so the wash ends
  up a similar hue to the letters and can reduce contrast. If you only have a
  transparent wordmark, place it on a solid brand-colour square before saving.

A handy way to normalize an arbitrary image onto a square, opaque tile (Pillow,
which the app already uses):

```python
from PIL import Image
CANVAS = 512
src = Image.open("my-logo.png").convert("RGB")   # or .jpg
src.thumbnail((int(CANVAS * 0.95), int(CANVAS * 0.95)), Image.Resampling.LANCZOS)
bg = (20, 20, 24)                                  # your brand background colour
canvas = Image.new("RGBA", (CANVAS, CANVAS), bg + (255,))
canvas.paste(src.convert("RGBA"),
             ((CANVAS - src.width) // 2, (CANVAS - src.height) // 2))
canvas.save("MY_STATION.png", "PNG")
```

## Adding or replacing a logo

The easiest way is the **web interface**: on the **Radio stations** page use the
**Upload a logo** control (PNG or JPEG, up to 4 MiB). The app converts the image
to PNG, proportionally scales it down to at most 512×512, and saves it under
`/etc/radio/logos/` with a cleaned version of the uploaded file name. The new
logo then appears in every preset's Logo dropdown — choose it, click **Save** on
the preset, then **Apply and restart PiSonic**. No `scp` or rebuild is needed.

To add a logo **as a vendored file in the repo** (e.g. for a shipped preset)
instead:

1. Put the image in `lib/mpd_service/logos/` (e.g. `MY_STATION.png`).
2. Reference it from the station's section in `lib/mpd_service/stations.conf`
   with `logo = MY_STATION.png`.
3. Apply it:
   - **On a running target:** copy the file over (the appliance's SSH server has
     no SFTP subsystem, so use legacy-protocol scp):
     ```bash
     scp -O MY_STATION.png root@<radio-ip>:/opt/pisonic/lib/mpd_service/logos/
     ssh root@<radio-ip> /etc/init.d/S90radio restart
     ```
     The restart makes the app re-read `stations.conf` and reload the art.
   - **For the built image:** just add the files to the repo and rebuild/reflash;
     `radio-app.mk` ships everything under `lib/` via `cp -a`, so no build change
     is needed.
4. If the logo is a **vendored** asset you intend to commit, refresh its SHA-256
   and provenance row in [`assets.md`](assets.md)
   (`shasum -a 256 lib/mpd_service/logos/MY_STATION.png`).

## The generated fallback tile

A station whose `logo=` is **blank or points at a missing file** does not show an
empty screen. The display renders a **generated initials tile** via
[`lib/display/logo_fallback.py`](../lib/display/logo_fallback.py):
a rounded square in a deterministic, name-derived colour with the station's
initials (e.g. `Jazz Radio` → `JR`, `MDR JUMP` → `MJ`). The colour is a stable
hash of the name, so a given station always looks the same and the art cache
stays valid. This means you can add a station first and drop in a real logo
later. (All shipped presets have a real logo, so the tile is only seen for
user-added logo-less stations.)

Unlike real station images, fallback tiles remain centred in the safe-area box
between the status and metadata zones; they are not enlarged and cropped to
fill the panel. This also applies to unreadable logo files.

The **Bluetooth** and **USB Audio** sources are special cases of the same
fallback: they never carry cover art, so instead of name-derived initials they
render a fixed source glyph on a muted-colour tile, keyed off the active source
name in `DisplayController._fallback_logo()`:

- **Bluetooth** → `render_bluetooth_tile` (Bluetooth mark on a muted-blue tile).
- **USB Audio** → `render_usb_tile` (USB trident on a muted-teal tile).

Both glyphs come from the committed SVGs under `radio_web/static/`
(`bluetooth-symbol.svg`, `usb-symbol.svg`). Because the appliance image ships
**no SVG rasteriser** (only Pillow), the SVGs are rasterised **once on a
build/dev host** by [`scripts/render-source-glyphs.py`](../scripts/render-source-glyphs.py)
into white-on-transparent PNGs under `lib/display/glyphs/` (committed, shipped
verbatim by `radio-app.mk`'s `cp -a lib/`). At runtime `logo_fallback` loads the
PNG, tints it to the theme colour via its alpha mask, and composites it centred
on the tile — faithful to the SVG with no runtime SVG dependency. Re-run the
script and re-commit the PNGs whenever a source SVG changes.

## Customizing the backdrop via `[ui]`

The PiSonic backdrop is themeable through the optional `[ui]` section of
[`lib/display/display.conf`](../lib/display/display.conf).
Every key is optional; leaving it out keeps the shipped default. The keys below
affect the backdrop visible above/below logos, through transparent areas, and
around generated fallback tiles. `scrim_opacity` controls the rectangular
panel's text-band darkening over any art.

| Key | Default | Effect |
| --- | --- | --- |
| `backdrop_top_scale` | `0.55` | Backdrop **top** row = `logo_dominant_colour × this`. Lower ⇒ darker top ⇒ **more contrast** with the (bright) logo. |
| `backdrop_bottom_scale` | `0.20` | Backdrop **bottom** row multiplier (the gradient fades down to this). |
| `backdrop_logo_blend` | `0.20` | How much of the blurred logo is mixed into the backdrop. Higher ⇒ the background looks more like a big blurry copy of the tile ⇒ **less** edge contrast. |
| `backdrop_blur` | `18` | Gaussian blur radius of that blurred-logo layer. |
| `scrim_opacity` | `0.55` | Darkening of the top/bottom chrome bands over the art. |
| `no_art_color` | `32, 32, 40` | Neutral backdrop colour used when a logo can't be colour-sampled. |

**Rule of thumb:** most station logos are *bright*, so **lower** top/bottom
scales (a darker backdrop) increase contrast. Raising the scales toward `1.0`+
brightens the background and *reduces* contrast — useful only if your logos are
dark. Colours accept `#RRGGBB`, an `r, g, b` triple, or the names `WHITE`/`BLACK`;
a malformed value is ignored (the default is used) and never blocks boot.

Example — a slightly brighter, lower-contrast look, tuned live on the target:

```ini
[ui]
backdrop_top_scale = 0.75
backdrop_bottom_scale = 0.30
```

```bash
# edit /opt/pisonic/lib/display/display.conf, then:
ssh root@<radio-ip> /etc/init.d/S90radio restart
```

## Licensing

The bundled station logos are broadcaster trademarks included only to identify
the shipped preset stations (the Deutschlandfunk marks are additionally CC0 on
Wikimedia Commons). If you redistribute your build, replace them with your own
stations' assets. See [`assets.md`](assets.md) for provenance and checksums.

## See also

- [`stations.md`](stations.md) — add/edit the preset stations and button order.
- [`assets.md`](assets.md) — vendored-asset policy, provenance, licensing, checksums.
- [`display-test.md`](display-test.md) — standalone display smoke test.
