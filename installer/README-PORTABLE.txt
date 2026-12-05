OrderCart - Portable Edition
============================

OrderCart collects WhatsApp order screenshots from your own WhatsApp groups and
saves the order id, customer name and delivery address for every internal
order number you own.  This folder is the complete application: there is
nothing to install and Python is not required.

START
-----
1. Double-click  OrderCart.exe
2. The first start opens the setup check.  It needs:
     - Microsoft Edge WebView2   (Windows 10/11 usually has it already;
                                  the app offers the installer if it is missing)
     - Docker Desktop            (runs the local WhatsApp engine)
     - Internet                  (OCR runs on Google Lens, plus the licence check)
   "Install everything" downloads and configures the pieces it needs.
3. Paste your licence key in the activation screen and press Activate.
4. Set the internal order range and press RUN.

THIS FOLDER IS THE APP
----------------------
Everything the app remembers lives next to OrderCart.exe:

    config.yaml     your settings (created when you save Settings)
    state\          resume state + the activation record
    assets\         downloaded screenshots and the OCR cache
    exports\        Excel, Notepad and label exports
    logs\           ordercart.log
    review\ failed\ screenshots that need a human look

Keep the folder together and you can move it to another disk, another PC or a
USB stick - the paths follow the executable, not the folder you launch it from.
Do not rename or delete the _internal folder: it carries the runtime, the UI
and the bundled libraries.

FIRST START ON A NEW PC
-----------------------
Windows may mark a downloaded ZIP as untrusted.  The included
OrderCart.exe.config tells the .NET runtime to allow the bundled WebView2
loader, so no manual unblocking is needed.  If Windows SmartScreen shows a
warning, choose "More info" then "Run anyway" (the build is not code-signed).

WHATSAPP ENGINE
---------------
The desktop app talks to a local WAHA container.  The first-run wizard can
install Docker Desktop and start it for you; the header badge shows
Docker / WAHA status afterwards, with a "Start Engine" button.
Your WhatsApp account is linked by scanning the QR code in
Settings -> Accounts.  No message data leaves your PC except the order
screenshots sent to Google Lens for OCR.

UPDATES
-------
OrderCart updates itself from the public GitHub Releases channel:

1. On start (and from Settings -> App updates -> Check for Updates) it asks
   the public release repository whether a newer version exists. Your chats,
   orders and settings are never uploaded.
2. Press "Update Now". The app downloads the portable ZIP and its
   SHA256SUMS.txt into a temporary folder, verifies the SHA-256, replaces only
   the application files (OrderCart.exe and _internal\), then restarts itself.
3. A failed or tampered download is deleted before anything is replaced: the
   running installation is left exactly as it was.

These stay untouched across an update:

    config.yaml     your settings
    state\          resume state + the activation record
    assets\         screenshots and the OCR cache
    exports\        Excel, Notepad and label exports
    logs\           ordercart.log
    review\ failed\ screenshots that need a human look
    *.db, *.sqlite, licence files, orders.csv and your own files

If this PC cannot self-update (for example a source checkout), use the
"Releases" button in Settings and copy your data folders into the new
portable folder. Always take a backup before replacing files by hand.

TROUBLESHOOTING
---------------
* Window does not open        -> install the WebView2 runtime (setup check
                                 offers it) and start the app again.
* "Docker / WAHA Offline"     -> start Docker Desktop, then press Start Engine.
* OCR errors                  -> the PC needs internet; screenshots are sent to
                                 Google Lens.
* Licence problem             -> Settings -> Accounts -> Licence -> Check again.
* Anything else               -> logs\ordercart.log holds the full run log.
