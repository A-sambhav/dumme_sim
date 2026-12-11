# PlatformIO pre-script: reads common/secrets.ini and passes the values to the
# firmware as C string macros (WIFI_SSID, WIFI_PASSWORD, OTA_PASSWORD).
# The "ota" env passes the OTA password to espota itself (platformio.ini).
import configparser
import os
import sys

Import("env")  # noqa: F821  (provided by PlatformIO)

path = os.path.join(env.subst("$PROJECT_DIR"), "..", "common", "secrets.ini")  # noqa: F821
if not os.path.isfile(path):
    sys.stderr.write(
        "\nMissing %s\nCopy secrets.ini.example to secrets.ini and fill it in.\n\n"
        % os.path.normpath(path))
    env.Exit(1)  # noqa: F821

cfg = configparser.RawConfigParser()
cfg.read(path)
s = cfg["secrets"]
ssid = s.get("wifi_ssid", "").strip()
wifi_pw = s.get("wifi_password", "").strip()
ota_pw = s.get("ota_password", "").strip()

env.Append(CPPDEFINES=[  # noqa: F821
    ("WIFI_SSID", env.StringifyMacro(ssid)),  # noqa: F821
    ("WIFI_PASSWORD", env.StringifyMacro(wifi_pw)),  # noqa: F821
    ("OTA_PASSWORD", env.StringifyMacro(ota_pw)),  # noqa: F821
])

