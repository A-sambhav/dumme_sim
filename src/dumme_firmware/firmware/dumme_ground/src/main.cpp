/*
 * Dumm-E ground ESP32: a wireless serial cable to the arm.
 *
 * Laptop USB serial (115200) lines -> ESP-NOW -> arm ESP32.
 * Arm replies ("OK ...", "ERR ...", "STATUS ...") -> printed on USB serial.
 * ROS (DummeInterface) talks to this board exactly as to the arm over USB.
 * Lines this board prints itself start with "#".
 *
 * Channel: ESP-NOW only works when both boards are on the same Wi-Fi channel.
 * The arm sits on the router's channel (or FALLBACK_CHANNEL without Wi-Fi), so
 * this board scans for WIFI_SSID to find that channel; it never connects.
 *
 * The last channel that worked is saved in flash and tried first at boot, so
 * the slow scan only happens on first use or after the arm stops answering.
 *
 * Pairing: until the arm has answered once, commands are broadcast. The first
 * reply gives the arm's MAC and later commands go to it directly (with
 * retries). After MAX_MISSES unanswered commands it rescans and re-pairs.
 */

#include <Arduino.h>
#include <Preferences.h>
#include <WiFi.h>
#include <esp_now.h>
#include <esp_wifi.h>

#define FALLBACK_CHANNEL  1
#define REPLY_TIMEOUT_MS  300
#define MAX_MISSES        3

const uint8_t BROADCAST[6] = {0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF};

uint8_t arm_mac[6];
bool have_arm = false;
bool discovering = false;  // the pending reply answers our own "?"
int channel = FALLBACK_CHANNEL;

bool awaiting_reply = false;
unsigned long sent_ms = 0;
int misses = 0;

char line[64];
size_t line_len = 0;
bool line_overflow = false;

struct Packet
{
  uint8_t mac[6];
  char text[128];
};
QueueHandle_t rx_queue;

void addPeer(const uint8_t *mac)
{
  if (esp_now_is_peer_exist(mac)) return;
  esp_now_peer_info_t peer = {};
  memcpy(peer.peer_addr, mac, 6);
  peer.channel = 0;  // current channel
  peer.encrypt = false;
  esp_now_add_peer(&peer);
}

int findChannel()
{
  if (strlen(WIFI_SSID) == 0) return FALLBACK_CHANNEL;
  // async=false, show_hidden=true, passive=false, 120 ms per channel
  int n = WiFi.scanNetworks(false, true, false, 120);
  for (int i = 0; i < n; i++)
  {
    if (WiFi.SSID(i) == WIFI_SSID)
    {
      int ch = WiFi.channel(i);
      WiFi.scanDelete();
      return ch;
    }
  }
  WiFi.scanDelete();
  return FALLBACK_CHANNEL;
}

void sendToArm(const char *text)
{
  const uint8_t *dest = have_arm ? arm_mac : BROADCAST;
  esp_now_send(dest, (const uint8_t *)text, strlen(text));
  awaiting_reply = true;
  sent_ms = millis();
}

Preferences prefs;

void useChannel(int ch)
{
  channel = ch;
  esp_wifi_set_channel(channel, WIFI_SECOND_CHAN_NONE);
  if (have_arm) esp_now_del_peer(arm_mac);
  have_arm = false;
  Serial.printf("# ground on channel %d, looking for arm\n", channel);
  sendToArm("?");
  discovering = true;
}

void tuneChannel()
{
  useChannel(findChannel());
}

void onEspNowRecv(const uint8_t *mac, const uint8_t *data, int len)
{
  Packet p;
  memcpy(p.mac, mac, 6);
  int n = min(len, (int)sizeof(p.text) - 1);
  memcpy(p.text, data, n);
  p.text[n] = '\0';
  xQueueSend(rx_queue, &p, 0);
}

void readSerial()
{
  while (Serial.available())
  {
    char c = Serial.read();
    if (c == '\r') continue;
    if (c == '\n')
    {
      line[line_len] = '\0';
      if (line_overflow)      Serial.println("ERR line too long");
      else if (line_len > 0)  { discovering = false; sendToArm(line); }
      line_len = 0;
      line_overflow = false;
    }
    else if (line_len < sizeof(line) - 1)
    {
      line[line_len++] = c;
    }
    else
    {
      line_overflow = true;
    }
  }
}

void readEspNow()
{
  Packet p;
  while (xQueueReceive(rx_queue, &p, 0) == pdTRUE)
  {
    if (!have_arm || memcmp(p.mac, arm_mac, 6) != 0)
    {
      memcpy(arm_mac, p.mac, 6);
      addPeer(arm_mac);
      have_arm = true;
      Serial.printf("# paired with arm %02X:%02X:%02X:%02X:%02X:%02X\n",
                    p.mac[0], p.mac[1], p.mac[2], p.mac[3], p.mac[4], p.mac[5]);
    }
    awaiting_reply = false;
    misses = 0;
    if (prefs.getInt("ch", 0) != channel) prefs.putInt("ch", channel);
    if (discovering) Serial.print("# ");
    discovering = false;
    Serial.println(p.text);
  }
}

void checkTimeout()
{
  if (!awaiting_reply || millis() - sent_ms < REPLY_TIMEOUT_MS) return;
  awaiting_reply = false;
  Serial.println("ERR no reply from arm");
  if (++misses >= MAX_MISSES)
  {
    misses = 0;
    tuneChannel();
  }
}

void setup()
{
  Serial.begin(115200);
  rx_queue = xQueueCreate(8, sizeof(Packet));

  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.disconnect();

  if (esp_now_init() != ESP_OK)
  {
    Serial.println("# ESP-NOW init FAILED");
    return;
  }
  esp_now_register_recv_cb(onEspNowRecv);
  addPeer(BROADCAST);

  Serial.printf("# Dumm-E ground ready, MAC %s\n", WiFi.macAddress().c_str());
  prefs.begin("ground", false);
  int saved = prefs.getInt("ch", 0);
  if (saved > 0) useChannel(saved);  // falls back to a scan after MAX_MISSES
  else tuneChannel();
}

void loop()
{
  readSerial();
  readEspNow();
  checkTimeout();
}
