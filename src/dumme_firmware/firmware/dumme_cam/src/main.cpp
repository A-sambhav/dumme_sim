/*
 * Dumm-E wrist camera: AI-Thinker ESP32-CAM on the home Wi-Fi.
 *
 *   http://dumme-cam.local:81/stream   MJPEG stream (one viewer at a time)
 *   http://dumme-cam.local/capture     single JPEG
 *   UDP port 5006: send "DMSB" every second to get frames as datagrams
 *   http://dumme-cam.local/            status text (fps, encode time, frame size)
 *   http://dumme-cam.local/control?quality=60&mode=color   JPEG quality 10-95,
 *                                       mode color | gray | half (160x120) | half_gray,
 *                                       size qvga | hqvga | qqvga (hardware-JPEG sensors only)
 *
 * Wi-Fi and OTA password come from ../common/secrets.ini. If Wi-Fi drops the
 * board keeps retrying; if it never connects within 30 s it reboots.
 */

#include <Arduino.h>
#include <ArduinoOTA.h>
#include <WiFi.h>
#include <esp_camera.h>
#include <img_converters.h>
#include <esp_http_server.h>
#include <Preferences.h>
#include <lwip/sockets.h>

#define HOSTNAME "dumme-cam"

// AI-Thinker ESP32-CAM pinout
#define PWDN_GPIO_NUM     32
#define RESET_GPIO_NUM    -1
#define XCLK_GPIO_NUM      0
#define SIOD_GPIO_NUM     26
#define SIOC_GPIO_NUM     27
#define Y9_GPIO_NUM       35
#define Y8_GPIO_NUM       34
#define Y7_GPIO_NUM       39
#define Y6_GPIO_NUM       36
#define Y5_GPIO_NUM       21
#define Y4_GPIO_NUM       19
#define Y3_GPIO_NUM       18
#define Y2_GPIO_NUM        5
#define VSYNC_GPIO_NUM    25
#define HREF_GPIO_NUM     23
#define PCLK_GPIO_NUM     22
#define FLASH_LED_PIN      4

#define BOUNDARY "dummeframe"

httpd_handle_t main_httpd = NULL;
httpd_handle_t stream_httpd = NULL;

bool sw_jpeg = false;  // sensor can't do JPEG: encode frames in software
const char *sensor_name = "unknown";

// Software JPEG is the bottleneck (~250 ms a frame at 320x240 on one core),
// so two encoder tasks, one per core, each grab and encode frames; the
// newest finished JPEG goes in `latest` and the stream sends that. They only
// run while someone watches. /control?quality=10-95 (and size= on OV2640).
volatile int jpeg_quality = 60;
// What the encoders make from each RGB565 frame (software JPEG only). Less
// work per frame = more frames: gray skips colour, half encodes 160x120
// (2x2 average, so 4x fewer pixels). Saved in NVS with the quality.
enum Mode { MODE_COLOR, MODE_GRAY, MODE_HALF, MODE_HALF_GRAY, MODE_COUNT };
const char *MODE_NAMES[MODE_COUNT] = {"color", "gray", "half", "half_gray"};
volatile int stream_mode = MODE_COLOR;
Preferences prefs;
const char *size_name = "qvga";
SemaphoreHandle_t latest_lock;
uint8_t *latest_jpg = NULL;
size_t latest_len = 0;
uint32_t latest_seq = 0;   // grab order of the frame in latest_jpg
uint32_t grab_seq = 0;
volatile uint32_t last_view_ms = 0;
// stats (exponential averages)
float stat_encode_ms = 0, stat_kb = 0, stat_fps = 0, stat_wait_ms = 0;
uint32_t stat_last_ms = 0, stat_frames = 0;

void fillPins(camera_config_t &c)
{
  c.ledc_channel = LEDC_CHANNEL_0;
  c.ledc_timer = LEDC_TIMER_0;
  c.pin_d0 = Y2_GPIO_NUM;  c.pin_d1 = Y3_GPIO_NUM;  c.pin_d2 = Y4_GPIO_NUM;
  c.pin_d3 = Y5_GPIO_NUM;  c.pin_d4 = Y6_GPIO_NUM;  c.pin_d5 = Y7_GPIO_NUM;
  c.pin_d6 = Y8_GPIO_NUM;  c.pin_d7 = Y9_GPIO_NUM;
  c.pin_xclk = XCLK_GPIO_NUM;
  c.pin_pclk = PCLK_GPIO_NUM;
  c.pin_vsync = VSYNC_GPIO_NUM;
  c.pin_href = HREF_GPIO_NUM;
  c.pin_sccb_sda = SIOD_GPIO_NUM;
  c.pin_sccb_scl = SIOC_GPIO_NUM;
  c.pin_pwdn = PWDN_GPIO_NUM;
  c.pin_reset = RESET_GPIO_NUM;
  c.xclk_freq_hz = 20000000;
  c.grab_mode = CAMERA_GRAB_LATEST;
  c.fb_location = psramFound() ? CAMERA_FB_IN_PSRAM : CAMERA_FB_IN_DRAM;
}

void reportSensor()
{
  sensor_t *sensor = esp_camera_sensor_get();
  if (!sensor) return;
  camera_sensor_info_t *info = esp_camera_sensor_get_info(&sensor->id);
  if (info) sensor_name = info->name;
  Serial.printf("Sensor %s (PID 0x%x), psram=%s, %s\n", sensor_name, sensor->id.PID,
                psramFound() ? "yes" : "no", sw_jpeg ? "software JPEG" : "hardware JPEG");
}

bool setupCamera()
{
  camera_config_t c = {};
  fillPins(c);
  c.pixel_format = PIXFORMAT_JPEG;
  c.frame_size = psramFound() ? FRAMESIZE_VGA : FRAMESIZE_QVGA;
  c.jpeg_quality = 12;
  c.fb_count = psramFound() ? 2 : 1;

  if (esp_camera_init(&c) == ESP_OK)
  {
    reportSensor();
    return true;
  }

  // Sensors like the GC2145 have no JPEG encoder: take RGB565 frames instead.
  esp_camera_deinit();
  camera_config_t r = {};
  fillPins(r);
  r.pixel_format = PIXFORMAT_RGB565;
  r.frame_size = FRAMESIZE_QVGA;  // 320x240: software JPEG is slow above this
  r.fb_count = psramFound() ? 3 : 1;  // two encoder tasks + one being filled
  esp_err_t err = esp_camera_init(&r);
  if (err != ESP_OK)
  {
    Serial.printf("Camera init FAILED 0x%x (check the ribbon cable)\n", err);
    return false;
  }
  sw_jpeg = true;
  reportSensor();
  return true;
}

// Gives a JPEG for the frame; *owned says whether the caller must free() it.
bool frameJpeg(camera_fb_t *fb, uint8_t **buf, size_t *len, bool *owned)
{
  if (fb->format == PIXFORMAT_JPEG)
  {
    *buf = fb->buf;
    *len = fb->len;
    *owned = false;
    return true;
  }
  *owned = true;
  int mode = stream_mode;
  if (mode == MODE_COLOR || fb->format != PIXFORMAT_RGB565)
    return frame2jpg(fb, jpeg_quality, buf, len);

  // Shrink and/or grey the frame into a buffer, then encode. The buffer must
  // be in PSRAM: two encoders taking ~40-77 KB of internal RAM starved Wi-Fi
  // and the camera dropped off the network (2026-12-16).
  const bool half = mode == MODE_HALF || mode == MODE_HALF_GRAY;
  const bool gray = mode == MODE_GRAY || mode == MODE_HALF_GRAY;
  const int w = fb->width, h = fb->height;
  const int ow = half ? w / 2 : w, oh = half ? h / 2 : h;
  const size_t n = (size_t)ow * oh * (gray ? 1 : 2);
  uint8_t *tmp = (uint8_t *)ps_malloc(n);
  if (!tmp) return false;

  const uint8_t *src = fb->buf;  // RGB565, high byte first
  uint8_t *dst = tmp;
  for (int y = 0; y < oh; y++)
  {
    for (int x = 0; x < ow; x++)
    {
      int r = 0, g = 0, b = 0;
      const int k = half ? 2 : 1;
      for (int dy = 0; dy < k; dy++)
        for (int dx = 0; dx < k; dx++)
        {
          const uint8_t *px = src + (((y * k + dy) * w) + x * k + dx) * 2;
          r += px[0] & 0xF8;
          g += ((px[0] & 0x07) << 5) | ((px[1] & 0xE0) >> 3);
          b += (px[1] & 0x1F) << 3;
        }
      if (half) { r >>= 2; g >>= 2; b >>= 2; }
      if (gray)
        *dst++ = (uint8_t)((r * 77 + g * 150 + b * 29) >> 8);
      else
      {
        *dst++ = (r & 0xF8) | (g >> 5);
        *dst++ = ((g << 3) & 0xE0) | (b >> 3);
      }
    }
  }
  bool ok = fmt2jpg(tmp, n, ow, oh, gray ? PIXFORMAT_GRAYSCALE : PIXFORMAT_RGB565,
                    jpeg_quality, buf, len);
  free(tmp);
  return ok;
}

const char *resetReason()
{
  switch (esp_reset_reason())
  {
    case ESP_RST_POWERON:  return "power-on";
    case ESP_RST_BROWNOUT: return "brownout (5V supply dipped)";
    case ESP_RST_SW:       return "software (OTA or restart)";
    case ESP_RST_PANIC:    return "crash";
    case ESP_RST_INT_WDT:
    case ESP_RST_TASK_WDT:
    case ESP_RST_WDT:      return "watchdog";
    case ESP_RST_EXT:      return "reset pin";
    default:               return "other";
  }
}

esp_err_t statusHandler(httpd_req_t *req)
{
  char buf[448];
  snprintf(buf, sizeof(buf), "dumme-cam ok\nsensor=%s jpeg=%s\nip=%s rssi=%d dBm uptime=%lus\nlast reset: %s\n"
           "mode=%s size=%s quality=%d fps=%.1f encode=%.0f ms wait=%.0f ms frame=%.1f KB\nstream: :81/stream\n",
           sensor_name, sw_jpeg ? "software" : "hardware",
           WiFi.localIP().toString().c_str(), WiFi.RSSI(), millis() / 1000, resetReason(),
           MODE_NAMES[stream_mode], size_name, jpeg_quality, stat_fps, stat_encode_ms, stat_wait_ms, stat_kb);
  httpd_resp_set_type(req, "text/plain");
  return httpd_resp_send(req, buf, HTTPD_RESP_USE_STRLEN);
}

esp_err_t captureHandler(httpd_req_t *req)
{
  camera_fb_t *fb = esp_camera_fb_get();
  if (!fb)
  {
    httpd_resp_send_500(req);
    return ESP_FAIL;
  }
  uint8_t *jpg;
  size_t len;
  bool owned;
  bool ok = frameJpeg(fb, &jpg, &len, &owned);
  esp_camera_fb_return(fb);
  if (!ok)
  {
    httpd_resp_send_500(req);
    return ESP_FAIL;
  }
  httpd_resp_set_type(req, "image/jpeg");
  esp_err_t res = httpd_resp_send(req, (const char *)jpg, len);
  if (owned) free(jpg);
  return res;
}

void encoderTask(void *)
{
  while (true)
  {
    if (millis() - last_view_ms > 3000)  // nobody watching: save power
    {
      delay(50);
      continue;
    }
    uint32_t tw = millis();
    camera_fb_t *fb = esp_camera_fb_get();
    if (!fb)
    {
      delay(10);
      continue;
    }
    tw = millis() - tw;  // waiting for the sensor
    xSemaphoreTake(latest_lock, portMAX_DELAY);
    uint32_t seq = ++grab_seq;
    xSemaphoreGive(latest_lock);

    uint32_t t0 = millis();
    uint8_t *jpg;
    size_t len;
    bool owned;
    bool ok = frameJpeg(fb, &jpg, &len, &owned);
    uint32_t enc = millis() - t0;
    if (ok && !owned)  // hardware JPEG: keep our own copy, give the fb back
    {
      uint8_t *copy = (uint8_t *)malloc(len);
      if (copy) memcpy(copy, jpg, len);
      jpg = copy;
      ok = copy != NULL;
    }
    esp_camera_fb_return(fb);
    if (!ok) continue;

    xSemaphoreTake(latest_lock, portMAX_DELAY);
    if (seq > latest_seq)  // the other core may have finished a newer one
    {
      free(latest_jpg);
      latest_jpg = jpg;
      latest_len = len;
      latest_seq = seq;
      jpg = NULL;
      uint32_t now = millis();
      stat_frames++;
      if (now - stat_last_ms >= 2000)  // frames finished per second, over 2 s
      {
        stat_fps = stat_frames * 1000.0f / (now - stat_last_ms);
        stat_frames = 0;
        stat_last_ms = now;
      }
      stat_encode_ms = 0.9f * stat_encode_ms + 0.1f * enc;
      stat_wait_ms = 0.9f * stat_wait_ms + 0.1f * tw;
      stat_kb = 0.9f * stat_kb + 0.1f * (len / 1024.0f);
    }
    xSemaphoreGive(latest_lock);
    free(jpg);  // NULL if it was kept
    vTaskDelay(2);  // let IDLE (task watchdog) and loop() (OTA) run
  }
}

esp_err_t streamHandler(httpd_req_t *req)
{
  httpd_resp_set_type(req, "multipart/x-mixed-replace;boundary=" BOUNDARY);
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");

  // Each frame went out as a small header packet plus the JPEG; with Nagle
  // on, lwIP held the second back until the laptop ACKed the first (delayed
  // ACK), costing up to ~200 ms a frame. No Nagle, and one send per frame.
  int one = 1;
  setsockopt(httpd_req_to_sockfd(req), IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));

  const size_t HDR = 96;  // room for the part header in front of the JPEG
  uint8_t *buf = NULL;
  size_t cap = 0;
  uint32_t sent_seq = 0;
  esp_err_t res = ESP_OK;
  while (res == ESP_OK)
  {
    last_view_ms = millis();
    size_t len = 0;
    xSemaphoreTake(latest_lock, portMAX_DELAY);
    if (latest_jpg && latest_seq != sent_seq)
    {
      if (HDR + latest_len > cap)
      {
        free(buf);
        cap = HDR + latest_len + 4096;
        buf = (uint8_t *)malloc(cap);
      }
      if (buf)
      {
        memcpy(buf + HDR, latest_jpg, latest_len);
        len = latest_len;
        sent_seq = latest_seq;
      }
    }
    xSemaphoreGive(latest_lock);
    if (!buf && cap) break;  // out of memory
    if (!len)
    {
      delay(5);
      continue;
    }
    char part[HDR];
    int hlen = snprintf(part, sizeof(part),
                        "\r\n--" BOUNDARY "\r\nContent-Type: image/jpeg\r\nContent-Length: %u\r\n\r\n",
                        len);
    memcpy(buf + HDR - hlen, part, hlen);  // header right before the JPEG
    res = httpd_resp_send_chunk(req, (const char *)buf + HDR - hlen, hlen + len);
  }
  free(buf);
  return res;  // viewer went away
}

// UDP video: anyone sending "DMSB" to UDP_PORT gets every new frame for 3 s
// (so viewers re-send it every second). Each frame goes out as datagrams of
// up to UDP_PAYLOAD bytes: "DM", seq (u32 LE), fragment index, fragment
// count, data. A lost packet costs one frame instead of a TCP retransmit
// stall, which on the weak hotspot link froze the stream for seconds.
#define UDP_PORT 5006
#define UDP_PAYLOAD 1400
volatile uint32_t udp_frames = 0, udp_drops = 0;

void udpTask(void *)
{
  int sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
  sockaddr_in addr = {};
  addr.sin_family = AF_INET;
  addr.sin_port = htons(UDP_PORT);
  addr.sin_addr.s_addr = htonl(INADDR_ANY);
  bind(sock, (sockaddr *)&addr, sizeof(addr));
  fcntl(sock, F_SETFL, fcntl(sock, F_GETFL, 0) | O_NONBLOCK);

  sockaddr_in peer = {};
  uint32_t peer_ms = 0, sent_seq = 0;
  uint8_t *frame = NULL;
  size_t cap = 0;
  static uint8_t pkt[8 + UDP_PAYLOAD];
  while (true)
  {
    char rx[8];
    sockaddr_in from;
    socklen_t flen = sizeof(from);
    int n;
    while ((n = recvfrom(sock, rx, sizeof(rx), 0, (sockaddr *)&from, &flen)) > 0)
      if (n >= 4 && !memcmp(rx, "DMSB", 4))
      {
        peer = from;
        peer_ms = millis();
      }
    if (!peer_ms || millis() - peer_ms > 3000)
    {
      delay(20);
      continue;
    }
    last_view_ms = millis();  // keeps the encoders running

    size_t len = 0;
    uint32_t seq = 0;
    xSemaphoreTake(latest_lock, portMAX_DELAY);
    if (latest_jpg && latest_seq != sent_seq)
    {
      if (latest_len > cap)
      {
        free(frame);
        cap = latest_len + 4096;
        frame = (uint8_t *)malloc(cap);
      }
      if (frame)
      {
        memcpy(frame, latest_jpg, latest_len);
        len = latest_len;
        seq = sent_seq = latest_seq;
      }
    }
    xSemaphoreGive(latest_lock);
    if (!len)
    {
      delay(3);
      continue;
    }
    size_t frags = (len + UDP_PAYLOAD - 1) / UDP_PAYLOAD;
    if (frags > 255) continue;
    bool dropped = false;
    for (size_t i = 0; i < frags && !dropped; i++)
    {
      size_t off = i * UDP_PAYLOAD, part = min((size_t)UDP_PAYLOAD, len - off);
      pkt[0] = 'D';
      pkt[1] = 'M';
      memcpy(pkt + 2, &seq, 4);
      pkt[6] = i;
      pkt[7] = frags;
      memcpy(pkt + 8, frame + off, part);
      // Out of Wi-Fi buffers: wait a moment once, then give up on this frame.
      if (sendto(sock, pkt, 8 + part, 0, (sockaddr *)&peer, sizeof(peer)) < 0)
      {
        delay(3);
        dropped = sendto(sock, pkt, 8 + part, 0, (sockaddr *)&peer, sizeof(peer)) < 0;
      }
    }
    if (dropped) udp_drops++;
    else udp_frames++;
  }
}

esp_err_t controlHandler(httpd_req_t *req)
{
  char q[64] = {0}, v[16];
  httpd_req_get_url_query_str(req, q, sizeof(q));
  if (httpd_query_key_value(q, "quality", v, sizeof(v)) == ESP_OK)
  {
    int n = atoi(v);
    if (n >= 10 && n <= 95)
    {
      jpeg_quality = n;
      prefs.putInt("quality", n);
      sensor_t *s = esp_camera_sensor_get();
      if (s && !sw_jpeg) s->set_quality(s, constrain(63 - n * 63 / 100, 4, 63));  // hardware scale: low = better
    }
  }
  if (httpd_query_key_value(q, "mode", v, sizeof(v)) == ESP_OK)
    for (int i = 0; i < MODE_COUNT; i++)
      if (!strcmp(v, MODE_NAMES[i]))
      {
        stream_mode = i;
        prefs.putInt("mode", i);
      }
  // Size changes only with a hardware-JPEG sensor: the GC2145 stops sending
  // frames if its size changes while running (tested 2026-12-16).
  if (!sw_jpeg && httpd_query_key_value(q, "size", v, sizeof(v)) == ESP_OK)
  {
    framesize_t fs = FRAMESIZE_INVALID;
    const char *name = NULL;
    if (!strcmp(v, "qvga"))  { fs = FRAMESIZE_QVGA;  name = "qvga"; }
    if (!strcmp(v, "hqvga")) { fs = FRAMESIZE_HQVGA; name = "hqvga"; }
    if (!strcmp(v, "qqvga")) { fs = FRAMESIZE_QQVGA; name = "qqvga"; }
    sensor_t *s = esp_camera_sensor_get();
    if (s && name && s->set_framesize(s, fs) == 0) size_name = name;
  }
  char buf[256];
  snprintf(buf, sizeof(buf), "{\"quality\":%d,\"mode\":\"%s\",\"size\":\"%s\",\"fps\":%.1f,"
           "\"encode_ms\":%.0f,\"wait_ms\":%.0f,\"kb\":%.1f,\"udp_frames\":%u,\"udp_drops\":%u}",
           jpeg_quality, MODE_NAMES[stream_mode], size_name, stat_fps, stat_encode_ms, stat_wait_ms, stat_kb,
           udp_frames, udp_drops);
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  return httpd_resp_send(req, buf, HTTPD_RESP_USE_STRLEN);
}

void startServers()
{
  httpd_config_t cfg = HTTPD_DEFAULT_CONFIG();
  cfg.server_port = 80;
  cfg.ctrl_port = 32768;
  httpd_uri_t status_uri = {"/", HTTP_GET, statusHandler, NULL};
  httpd_uri_t capture_uri = {"/capture", HTTP_GET, captureHandler, NULL};
  httpd_uri_t control_uri = {"/control", HTTP_GET, controlHandler, NULL};
  if (httpd_start(&main_httpd, &cfg) == ESP_OK)
  {
    httpd_register_uri_handler(main_httpd, &status_uri);
    httpd_register_uri_handler(main_httpd, &capture_uri);
    httpd_register_uri_handler(main_httpd, &control_uri);
  }

  cfg.server_port = 81;
  cfg.ctrl_port = 32769;
  httpd_uri_t stream_uri = {"/stream", HTTP_GET, streamHandler, NULL};
  if (httpd_start(&stream_httpd, &cfg) == ESP_OK)
  {
    httpd_register_uri_handler(stream_httpd, &stream_uri);
  }
}

void setup()
{
  Serial.begin(115200);
  pinMode(FLASH_LED_PIN, OUTPUT);
  digitalWrite(FLASH_LED_PIN, LOW);

  prefs.begin("cam", false);
  jpeg_quality = constrain(prefs.getInt("quality", 60), 10, 95);
  stream_mode = constrain(prefs.getInt("mode", MODE_COLOR), 0, MODE_COUNT - 1);
  bool cam_ok = setupCamera();

  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.setHostname(HOSTNAME);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  Serial.printf("Connecting to Wi-Fi '%s'", WIFI_SSID);
  unsigned long start = millis();
  while (WiFi.status() != WL_CONNECTED)
  {
    if (millis() - start > 30000)
    {
      Serial.println("\nWi-Fi failed, rebooting");
      ESP.restart();
    }
    delay(250);
    Serial.print(".");
  }
  Serial.printf("\nWi-Fi up: ip=%s rssi=%d\n", WiFi.localIP().toString().c_str(), WiFi.RSSI());

  ArduinoOTA.setHostname(HOSTNAME);
  if (strlen(OTA_PASSWORD) > 0) ArduinoOTA.setPassword(OTA_PASSWORD);
  ArduinoOTA.begin();

  if (cam_ok)
  {
    latest_lock = xSemaphoreCreateMutex();
    // jpge keeps its encoder state on the stack: give the tasks room.
    xTaskCreatePinnedToCore(encoderTask, "jpg0", 16384, NULL, 1, NULL, 0);
    xTaskCreatePinnedToCore(encoderTask, "jpg1", 16384, NULL, 1, NULL, 1);
    startServers();
    xTaskCreatePinnedToCore(udpTask, "udp", 6144, NULL, 3, NULL, 0);
  }
  Serial.printf("Dumm-E cam ready: http://%s:81/stream\n", WiFi.localIP().toString().c_str());
}

void loop()
{
  // Off Wi-Fi for 20 s (router gone, or something starved the stack):
  // restart rather than sit unreachable.
  static uint32_t wifi_lost_ms = 0;
  if (WiFi.status() != WL_CONNECTED)
  {
    if (!wifi_lost_ms) wifi_lost_ms = millis();
    else if (millis() - wifi_lost_ms > 20000) ESP.restart();
  }
  else wifi_lost_ms = 0;

  ArduinoOTA.handle();
  delay(10);
}
