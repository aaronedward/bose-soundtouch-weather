# TODO

- [x] Add a function to query for soundtouch devices on the network and give option to select one.
- [ ] Fix/enable display scrolling for longer weather strings in `wave_display.py` (confirmed: Wave OLED scrolls once on initial `SetAVTransportURI`, then rests truncated without ellipses): test whether re-sending the same `<dc:title>` (or alternating pages) re-triggers scrolling cleanly without a `UPNP` flash, measure exact screen char width, and consider shortening long `WEATHER_CODE_MAP` strings (plus fixing `MODERATESHOWERS`).
