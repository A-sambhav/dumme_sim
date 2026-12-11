/*
 * Dumm-E wrist camera: AI-Thinker ESP32-CAM on the home Wi-Fi.
 *
 *   http://dumme-cam.local:81/stream   MJPEG stream (one viewer at a time)
 *   http://dumme-cam.local/capture     single JPEG
 *   http://dumme-cam.local/            status text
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
  r.fb_count = psramFound() ? 2 : 1;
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
  return frame2jpg(fb, 80, buf, len);
}

esp_err_t statusHandler(httpd_req_t *req)
{
  char buf[200];
  snprintf(buf, sizeof(buf), "dumme-cam ok\nsensor=%s jpeg=%s\nip=%s rssi=%d dBm uptime=%lus\nstream: :81/stream\n",
           sensor_name, sw_jpeg ? "software" : "hardware",
           WiFi.localIP().toString().c_str(), WiFi.RSSI(), millis() / 1000);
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

esp_err_t streamHandler(httpd_req_t *req)
{
  httpd_resp_set_type(req, "multipart/x-mixed-replace;boundary=" BOUNDARY);
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");

  char part[96];
  while (true)
  {
    camera_fb_t *fb = esp_camera_fb_get();
    if (!fb) return ESP_FAIL;

    uint8_t *jpg;
    size_t len;
    bool owned;
    bool ok = frameJpeg(fb, &jpg, &len, &owned);
    if (owned) esp_camera_fb_return(fb);  // raw frame no longer needed
    if (!ok) return ESP_FAIL;

    int hlen = snprintf(part, sizeof(part),
                        "\r\n--" BOUNDARY "\r\nContent-Type: image/jpeg\r\nContent-Length: %u\r\n\r\n",
                        len);
    esp_err_t res = httpd_resp_send_chunk(req, part, hlen);
    if (res == ESP_OK) res = httpd_resp_send_chunk(req, (const char *)jpg, len);
    if (owned) free(jpg);
    else esp_camera_fb_return(fb);
    if (res != ESP_OK) return res;  // viewer went away
  }
}

void startServers()
{
  httpd_config_t cfg = HTTPD_DEFAULT_CONFIG();
  cfg.server_port = 80;
  cfg.ctrl_port = 32768;
  httpd_uri_t status_uri = {"/", HTTP_GET, statusHandler, NULL};
  httpd_uri_t capture_uri = {"/capture", HTTP_GET, captureHandler, NULL};
  if (httpd_start(&main_httpd, &cfg) == ESP_OK)
  {
    httpd_register_uri_handler(main_httpd, &status_uri);
    httpd_register_uri_handler(main_httpd, &capture_uri);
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

  if (cam_ok) startServers();
  Serial.printf("Dumm-E cam ready: http://%s:81/stream\n", WiFi.localIP().toString().c_str());
}

void loop()
{
  ArduinoOTA.handle();
  delay(10);
}
