CAN Tool
========

BEFORE YOU USE IT: install the driver of your CAN interface
-----------------------------------------------------------
The hardware drivers are NOT part of this folder (the vendors' installers are large). Install the one
you need on the PC first:

  Vector (VN5610A, CANcase, virtual channels ...)   the Vector driver. It is installed with CANoe /
                                                    CANalyzer, or on its own with "Vector Driver Setup".
  ICS neoVI / ValueCAN                              the Intrepid neoVI driver (icsneo40.dll), installed
                                                    with Vehicle Spy or the Intrepid driver setup.
  PCAN / Kvaser / IXXAT / USB2CAN                   the vendor's driver.

Without it the Connect dialog finds no hardware and shows this warning.

Install CAN Tool
----------------
1. Copy this whole folder to the PC (any location, e.g. C:\CAN_Tool).
2. Double-click install.bat: it checks for the Vector / neoVI driver and creates the "CAN Tool"
   shortcut on the desktop. CAN_Tool.exe needs no installation and can also be started directly.

Connect
-------
Open Connect, pick the interface, then the channel from the dropdown (it lists the hardware that is
attached; Refresh searches again). Vector accepts only the listed channels. For the other interfaces
you can also type a channel (e.g. HSCAN3 for neoVI) - the neoVI list offers HS CAN 1 and HS CAN 2.

What is in this folder
----------------------
CAN_Tool.exe             the program
install.bat              desktop shortcut + driver check
drivers\vector\          Vector XL API (vxlapi64.dll / vxlapi.dll). A fallback for the tool only; the
                         Vector driver itself still has to be installed.
seed_key\x64, x86\       SeedKeyDcsd.dll for the UDS tab (pick the folder that matches CAN_Tool.exe)
sequences\               example programming sequences and their description (Software Download page)

Troubleshooting
---------------
"No ... hardware found" in the Connect dialog
    The driver is missing, or the device is not connected / not powered. Install the driver, connect
    the device and press Refresh.
"Vector XL API runtime DLL was not detected"
    drivers\vector must sit next to CAN_Tool.exe, or the Vector driver must be installed.
