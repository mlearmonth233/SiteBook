# Site Book

The full guide is GUIDE.html (open it in a browser, or click Guide in the app).

Turns a folder of Cisco device captures into an IT/OT Sitebook (same layout as the NEET toolset's) and a Visio (.vsdx) topology diagram.
With your own Visio template and stencils (added on Settings) it also draws rack elevations, one page per cabinet from the
low-level design, and fills your network diagram template's Core, Distro and Server Switches pages. Runs on your own computer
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

With the drawings on your own Visio files:

    python3 sitebook_cli.py "/path/to/captures" --site "Site 1234 Plant" --lld "LLD.xlsx" \
        --template "Network_Diagram_Template.vsdx" --stencil "Favorites.vssm" --stencil "OT_Switches.vssm"

## Rack elevations and your template

- Settings > Your Visio template and stencils: a .vsdx/.vstx template and .vssx/.vssm stencils (Visio 2013 or later).
  They are kept in `data/visio`. Stencil macros are never opened or run, and aren't copied into the drawings.
- Racks: the LLD's Equipment sheet gives each device's cabinet (Physical Location), PDU feeds and role. Devices are
  auto-stacked as a draft (an RU column wins) and glued to the rack rails; DIN-rail switches go beside the rack or on OT panel pages.
- Template: shape data on the template's slots (`_VisDM_*`, `NEET_Slot`) is filled from the captures and the LLD;
  ports come from CDP/LLDP; unused slots are removed. The OT core gets its own page from the template's OT core shape.
- Hostname conventions (Settings): role codes (default SWC core, SWD distribution, SWA access, SWS server, RTR router,
  FWL firewall, WLC) and IT / OT (default P0 / O0 after the site code) decide roles and IT/OT in the drawings.

## What is in the site book

Summary (checks with links), Devices, Inventory, Interfaces, Neighbours (CDP+LLDP), Links (both ends,
native VLAN or mode mismatches), Trunks, Port-channels, vPC, Site VLANs, VLANs, STP roots/blocked/ports,
IP interfaces, Routing, ARP, MAC table (with IPs from ARP), PoE, and CLI check (which commands each device
captured, failed or doesn't support).

## Data and secrets

- Site books and history are kept in `data/` next to app.py (`SITEBOOK_DATA` changes this).
- Uploaded captures and low-level designs are deleted once the book is built. A folder given as a path is read in place.
- Your Visio template and stencils stay in `data/visio` until you remove them on Settings. Never commit them: `data/` is git-ignored.
- The site book never copies config lines. Passwords, keys and SNMP communities are not included.
  The **captures** do contain them, so keep the capture folders in work storage only.
