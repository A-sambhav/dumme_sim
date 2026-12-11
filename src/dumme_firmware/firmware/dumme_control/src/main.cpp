/*
 * Dumm-E arm firmware (ESP32 + 5 servos).
 *
 * 4 joints, 5 servos:
 *   base      -> GPIO 13
 *   shoulder  -> GPIO 12 (left) + GPIO 14 (right, mirrored: 180 - x)
 *   elbow     -> GPIO 27
 *   wrist     -> GPIO 26
 *
 * Commands arrive over USB serial (115200) or over ESP-NOW from the ground
 * ESP32. Both use the same text lines, whole degrees 0-180:
 *   "base shoulder elbow wrist"   e.g. "90 45 120 30"
 *   "base shoulder elbow"         (wrist unchanged)
 *   "?"                           status
 * Replies "OK b s e w", "STATUS ..." or "ERR <reason>", sent back to whichever
 * link the command came from. A garbled line never moves a servo.
 *
 * Motion is smooth: every command starts a quintic (minimum-jerk) move from
 * the current position *and velocity* to the target, ending at rest. All
 * joints of one command finish together, and peak speed/acceleration stay
 * under MAX_VEL / MAX_ACC. A new command mid-move blends in without a jerk,
 * so streamed commands (ROS) are fine too. STATUS reports moving=0/1.
 *
 * Wi-Fi (from ../common/secrets.ini) is used for OTA updates and fixes the
 * radio channel for ESP-NOW to the router's channel. Without Wi-Fi the arm
 * stays on FALLBACK_CHANNEL; the ground ESP32 uses the same rule.
 */

#include <Arduino.h>
#include <ArduinoOTA.h>
#include <ESP32Servo.h>
#include <WiFi.h>
#include <esp_now.h>
#include <esp_wifi.h>

#define PIN_BASE        13
#define PIN_SHOULDER_L  12
#define PIN_SHOULDER_R  14
#define PIN_ELBOW       27
#define PIN_WRIST       26

#define PULSE_MIN_US   500
#define PULSE_MAX_US  2400
#define START_DEG       90
#define UPDATE_MS       10      // servo update period
#define MAX_VEL       90.0f     // deg/s, peak joint speed
#define MAX_ACC      240.0f     // deg/s^2, peak joint acceleration
#define MIN_MOVE_S     0.3f     // shortest move; lets streamed commands blend

#define HOSTNAME          "dumme-arm"
#define FALLBACK_CHANNEL  1
#define WIFI_TIMEOUT_MS   15000

enum { BASE, SHOULDER, ELBOW, WRIST, N_JOINTS };

Servo base_s, shoulder_l, shoulder_r, elbow_s, wrist_s;

int target_deg[N_JOINTS] = {START_DEG, START_DEG, START_DEG, START_DEG};

// One quintic segment per joint: p(t) = sum c[k] t^k for t in [0, move_T].
float coef[N_JOINTS][6];
float move_T = 0;
unsigned long move_start_us = 0;
bool moving = false;

char line[64];
size_t line_len = 0;
bool line_overflow = false;
unsigned long last_update_ms = 0;
bool wifi_ok = false;

// ESP-NOW receive runs in the Wi-Fi task; hand packets to loop() via a queue.
struct Packet
{
  uint8_t mac[6];
  char text[64];
};
QueueHandle_t rx_queue;

int degToUs(float deg)
{
  deg = constrain(deg, 0.0f, 180.0f);
  return (int)lroundf(PULSE_MIN_US + deg * (PULSE_MAX_US - PULSE_MIN_US) / 180.0f);
}

void writeJoint(int joint, float deg)
{
  switch (joint)
  {
    case BASE:     base_s.writeMicroseconds(degToUs(deg)); break;
    case SHOULDER: shoulder_l.writeMicroseconds(degToUs(deg));
                   shoulder_r.writeMicroseconds(degToUs(180.0f - deg)); break;
    case ELBOW:    elbow_s.writeMicroseconds(degToUs(deg)); break;
    case WRIST:    wrist_s.writeMicroseconds(degToUs(deg)); break;
  }
}

// Position, velocity and acceleration of joint i at time t into the move.
void evalJoint(int i, float t, float *p, float *v, float *a)
{
  if (t > move_T) t = move_T;
  const float *c = coef[i];
  *p = c[0] + t * (c[1] + t * (c[2] + t * (c[3] + t * (c[4] + t * c[5]))));
  *v = c[1] + t * (2 * c[2] + t * (3 * c[3] + t * (4 * c[4] + t * 5 * c[5])));
  *a = 2 * c[2] + t * (6 * c[3] + t * (12 * c[4] + t * 20 * c[5]));
}

float moveTime()
{
  return moving ? (micros() - move_start_us) / 1e6f : move_T;
}

// Quintic coefficients from (p0, v0, a0) to (p1, 0, 0) over T.
void quintic(float *c, float p0, float v0, float a0, float p1, float T)
{
  float h = p1 - p0;
  float T2 = T * T, T3 = T2 * T, T4 = T3 * T, T5 = T4 * T;
  c[0] = p0;
  c[1] = v0;
  c[2] = a0 / 2;
  c[3] = (20 * h - 12 * v0 * T - 3 * a0 * T2) / (2 * T3);
  c[4] = (-30 * h + 16 * v0 * T + 3 * a0 * T2) / (2 * T4);
  c[5] = (12 * h - 6 * v0 * T - a0 * T2) / (2 * T5);
}

// Peak |velocity| and |acceleration| of a quintic over [0, T], sampled.
void quinticPeaks(const float *c, float T, float *pv, float *pa)
{
  *pv = 0;
  *pa = 0;
  for (int k = 1; k <= 16; k++)
  {
    float t = T * k / 16;
    float v = c[1] + t * (2 * c[2] + t * (3 * c[3] + t * (4 * c[4] + t * 5 * c[5])));
    float a = 2 * c[2] + t * (6 * c[3] + t * (12 * c[4] + t * 20 * c[5]));
    *pv = fmaxf(*pv, fabsf(v));
    *pa = fmaxf(*pa, fabsf(a));
  }
}

// Starts a smooth move to target_deg from wherever the arm is right now,
// keeping its current velocity and acceleration (no jerk on retarget).
void planMove()
{
  float t_now = moveTime();
  float p0[N_JOINTS], v0[N_JOINTS], a0[N_JOINTS];
  float T = MIN_MOVE_S;
  for (int i = 0; i < N_JOINTS; i++)
  {
    evalJoint(i, t_now, &p0[i], &v0[i], &a0[i]);
    float d = fabsf(target_deg[i] - p0[i]);
    // Minimum-jerk from rest: peak v = 1.875 d/T, peak a = 5.774 d/T^2.
    T = fmaxf(T, 1.875f * d / MAX_VEL);
    T = fmaxf(T, sqrtf(5.774f * d / MAX_ACC));
    T = fmaxf(T, fabsf(v0[i]) / MAX_ACC);
  }

  // Starting while already moving can need longer; stretch T until every
  // joint stays within the limits (2% slack for sampling).
  for (int iter = 0; iter < 30; iter++)
  {
    bool ok = true;
    for (int i = 0; i < N_JOINTS; i++)
    {
      quintic(coef[i], p0[i], v0[i], a0[i], target_deg[i], T);
      float pv, pa;
      quinticPeaks(coef[i], T, &pv, &pa);
      if (pv > MAX_VEL * 1.02f || pa > MAX_ACC * 1.02f) ok = false;
    }
    if (ok) break;
    T *= 1.15f;
  }

  move_T = T;
  move_start_us = micros();
  moving = true;
}

void holdAt(const int *deg)
{
  for (int i = 0; i < N_JOINTS; i++)
  {
    coef[i][0] = deg[i];
    for (int k = 1; k < 6; k++) coef[i][k] = 0;
  }
  move_T = 0;
  moving = false;
}

// Parses one command line and fills `reply` with the answer.
void handleLine(const char *text, char *reply, size_t reply_size)
{
  if (strcmp(text, "?") == 0)
  {
    snprintf(reply, reply_size, "STATUS %d %d %d %d moving=%d wifi=%s ip=%s ch=%d",
             target_deg[0], target_deg[1], target_deg[2], target_deg[3], moving ? 1 : 0,
             wifi_ok ? "up" : "down", WiFi.localIP().toString().c_str(),
             WiFi.channel());
    return;
  }

  int v[N_JOINTS];
  char extra;
  int n = sscanf(text, "%d %d %d %d %c", &v[0], &v[1], &v[2], &v[3], &extra);

  if (n == 3)
  {
    v[WRIST] = target_deg[WRIST];
  }
  else if (n != 4)
  {
    snprintf(reply, reply_size, "ERR expected 'base shoulder elbow wrist', got: %s", text);
    return;
  }

  for (int i = 0; i < N_JOINTS; i++)
  {
    if (v[i] < 0 || v[i] > 180)
    {
      snprintf(reply, reply_size, "ERR value out of 0-180: %s", text);
      return;
    }
  }

  for (int i = 0; i < N_JOINTS; i++) target_deg[i] = v[i];
  planMove();
  snprintf(reply, reply_size, "OK %d %d %d %d", v[0], v[1], v[2], v[3]);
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
      if (line_overflow)
      {
        Serial.println("ERR line too long");
      }
      else if (line_len > 0)
      {
        char reply[96];
        handleLine(line, reply, sizeof(reply));
        Serial.println(reply);
      }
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

void onEspNowRecv(const uint8_t *mac, const uint8_t *data, int len)
{
  Packet p;
  memcpy(p.mac, mac, 6);
  int n = min(len, (int)sizeof(p.text) - 1);
  memcpy(p.text, data, n);
  while (n > 0 && (p.text[n - 1] == '\n' || p.text[n - 1] == '\r')) n--;
  p.text[n] = '\0';
  xQueueSend(rx_queue, &p, 0);
}

void readEspNow()
{
  Packet p;
  while (xQueueReceive(rx_queue, &p, 0) == pdTRUE)
  {
    char reply[96];
    handleLine(p.text, reply, sizeof(reply));

    if (!esp_now_is_peer_exist(p.mac))
    {
      esp_now_peer_info_t peer = {};
      memcpy(peer.peer_addr, p.mac, 6);
      peer.channel = 0;  // current channel
      peer.encrypt = false;
      esp_now_add_peer(&peer);
    }
    esp_now_send(p.mac, (const uint8_t *)reply, strlen(reply));
    Serial.printf("[espnow] %s -> %s\n", p.text, reply);
  }
}

void updateServos()
{
  unsigned long now = millis();
  if (now - last_update_ms < UPDATE_MS) return;
  last_update_ms = now;
  if (!moving) return;

  float t = moveTime();
  for (int i = 0; i < N_JOINTS; i++)
  {
    float p, v, a;
    evalJoint(i, t, &p, &v, &a);
    writeJoint(i, p);
  }
  if (t >= move_T) holdAt(target_deg);
}

void setupWifi()
{
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);  // modem sleep makes ESP-NOW drop packets
  WiFi.setHostname(HOSTNAME);

  if (strlen(WIFI_SSID) > 0)
  {
    Serial.printf("Connecting to Wi-Fi '%s'", WIFI_SSID);
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
    unsigned long start = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - start < WIFI_TIMEOUT_MS)
    {
      delay(250);
      Serial.print(".");
    }
    Serial.println();
    wifi_ok = WiFi.status() == WL_CONNECTED;
  }

  if (wifi_ok)
  {
    Serial.printf("Wi-Fi up: ip=%s channel=%d\n",
                  WiFi.localIP().toString().c_str(), WiFi.channel());
    ArduinoOTA.setHostname(HOSTNAME);
    if (strlen(OTA_PASSWORD) > 0) ArduinoOTA.setPassword(OTA_PASSWORD);
    ArduinoOTA.onStart([]() { Serial.println("OTA update starting"); });
    ArduinoOTA.onEnd([]() { Serial.println("OTA update done, rebooting"); });
    ArduinoOTA.begin();
  }
  else
  {
    // Stop reconnect attempts, which hop channels, and park on the fallback.
    WiFi.setAutoReconnect(false);
    WiFi.disconnect();
    esp_wifi_set_channel(FALLBACK_CHANNEL, WIFI_SECOND_CHAN_NONE);
    Serial.printf("Wi-Fi not connected (no OTA); ESP-NOW on channel %d\n", FALLBACK_CHANNEL);
  }
}

void setup()
{
  Serial.begin(115200);

  ESP32PWM::allocateTimer(0);
  ESP32PWM::allocateTimer(1);
  ESP32PWM::allocateTimer(2);
  ESP32PWM::allocateTimer(3);

  Servo *servos[] = {&base_s, &shoulder_l, &shoulder_r, &elbow_s, &wrist_s};
  int pins[] = {PIN_BASE, PIN_SHOULDER_L, PIN_SHOULDER_R, PIN_ELBOW, PIN_WRIST};
  for (int i = 0; i < 5; i++)
  {
    servos[i]->setPeriodHertz(50);
    servos[i]->attach(pins[i], PULSE_MIN_US, PULSE_MAX_US);
  }
  holdAt(target_deg);
  for (int i = 0; i < N_JOINTS; i++) writeJoint(i, START_DEG);

  rx_queue = xQueueCreate(8, sizeof(Packet));
  setupWifi();

  if (esp_now_init() == ESP_OK)
  {
    esp_now_register_recv_cb(onEspNowRecv);
    Serial.printf("ESP-NOW ready, arm MAC %s\n", WiFi.macAddress().c_str());
  }
  else
  {
    Serial.println("ESP-NOW init FAILED (USB serial still works)");
  }

  Serial.println("Dumm-E ready: send 'base shoulder elbow wrist'");
}

void loop()
{
  readSerial();
  readEspNow();
  updateServos();
  if (wifi_ok) ArduinoOTA.handle();
}
