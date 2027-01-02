"""Version of pws-bridge-mcp.

Version syntax follows the target Photon Workshop version plus a two-digit
bridge revision:

    <PWS major>.<PWS minor>.<PWS patch>-r<NN>     NN = 01..99

The revision belongs to the PWS base version.  When PWS changes, switch the
base version and start its revision series again at r01.
"""

__version__ = "4.3.0-r02"
PWS_VERSION = "4.3.0"
REVISION = 2
