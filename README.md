# Site Book

The full guide is GUIDE.html (open it in a browser, or click Guide in the app).

Turns a folder of Cisco device captures into an IT/OT Sitebook (same layout as the NEET toolset's) and a Visio (.vsdx) topology diagram. Runs on your own computer
and you use it in your browser. There is no login: it only accepts connections from this computer.

Supported captures: IOS, IOS-XE (Catalyst, Rockwell Stratix) and NX-OS. Two layouts are read:
- NCM style: `HOST_yyyymmdd_hhmmss.cfg` plus `HOST_additional_commands_..._.txt`, where commands start with `$ show ...`
- terminal logs with `HOST#show ...` prompts

## Install (once)

    cd SiteBook
    python3 -m pip install --user -r requirements.txt

## Run

    python3 app.py

Your browser opens at http://127.0.0.1:8080.
Stop it with Ctrl+C in the Terminal. The "development server" message Flask prints is normal for a tool
that only you use on your own computer.

Options:
- `--port 8090`: use another port
- `--no-browser`: don't open the browser

## Capture check

Before building, every switch/router/WLC/firewall seen in CDP/LLDP is checked for a capture. If any are missing,
the run pauses: add the files, re-check, continue anyway, or cancel. Untick it on the New page, or use `--yes` / `--no-check`
on the command line.

## Without the browser

    python3 sitebook_cli.py "/path/to/captures" --site "Site 1234 Plant"

## What is in the site book

Summary (checks with links), Devices, Inventory, Interfaces, Neighbours (CDP+LLDP), Links (both ends,
native VLAN or mode mismatches), Trunks, Port-channels, vPC, Site VLANs, VLANs, STP roots/blocked/ports,
IP interfaces, Routing, ARP, MAC table (with IPs from ARP), PoE, and CLI check (which commands each device
captured, failed or doesn't support).

## Data and secrets

- Site books and history are kept in `data/` next to app.py (`SITEBOOK_DATA` changes this).
- Uploaded captures are deleted once the book is built. A folder given as a path is read in place.
- The site book never copies config lines. Passwords, keys and SNMP communities are not included.
  The **captures** do contain them, so keep the capture folders in work storage only.
