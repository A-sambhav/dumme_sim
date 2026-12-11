/*
 * Dumm-E arm firmware (ESP32 + 5 servos), USB serial to the laptop.
 *
 * 4 joints, 5 servos:
 *   base      -> GPIO 13
 *   shoulder  -> GPIO 12 (left) + GPIO 14 (right, mirrored: 180 - x)
 *   elbow     -> GPIO 27
 *   wrist     -> GPIO 26
 *
 * Serial 115200, one command per line, whole degrees 0-180:
 *   "base shoulder elbow wrist\n"   e.g. "90 45 120 30"
 *   "base shoulder elbow\n"         (old 3-value form, wrist unchanged)
 * Replies "OK b s e w" or "ERR <reason>". A garbled line never moves a servo.
 * Servos step 1 degree every STEP_MS toward the target without blocking serial.
 */

#include <Arduino.h>
#include <ESP32Servo.h>

#define PIN_BASE        13
#define PIN_SHOULDER_L  12
#define PIN_SHOULDER_R  14
#define PIN_ELBOW       27
#define PIN_WRIST       26

#define PULSE_MIN_US   500
#define PULSE_MAX_US  2400
#define START_DEG       90
#define STEP_MS          5

enum { BASE, SHOULDER, ELBOW, WRIST, N_JOINTS };

Servo base_s, shoulder_l, shoulder_r, elbow_s, wrist_s;

int current_deg[N_JOINTS] = {START_DEG, START_DEG, START_DEG, START_DEG};
int target_deg[N_JOINTS]  = {START_DEG, START_DEG, START_DEG, START_DEG};

char line[64];
size_t line_len = 0;
bool line_overflow = false;
unsigned long last_step_ms = 0;

void writeJoint(int joint, int deg)
{
  switch (joint)
  {
    case BASE:     base_s.write(deg); break;
    case SHOULDER: shoulder_l.write(deg); shoulder_r.write(180 - deg); break;
    case ELBOW:    elbow_s.write(deg); break;
    case WRIST:    wrist_s.write(deg); break;
  }
}

void handleLine(const char *text)
{
  int v[N_JOINTS];
  char extra;
  int n = sscanf(text, "%d %d %d %d %c", &v[0], &v[1], &v[2], &v[3], &extra);

  if (n == 3)
  {
    v[WRIST] = target_deg[WRIST];
  }
  else if (n != 4)
  {
    Serial.print("ERR expected 'base shoulder elbow wrist', got: ");
    Serial.println(text);
    return;
  }

  for (int i = 0; i < N_JOINTS; i++)
  {
    if (v[i] < 0 || v[i] > 180)
    {
      Serial.print("ERR value out of 0-180: ");
      Serial.println(text);
      return;
    }
  }

  for (int i = 0; i < N_JOINTS; i++) target_deg[i] = v[i];

  Serial.printf("OK %d %d %d %d\n", v[0], v[1], v[2], v[3]);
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
      else if (line_len > 0)  handleLine(line);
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

void stepServos()
{
  unsigned long now = millis();
  if (now - last_step_ms < STEP_MS) return;
  last_step_ms = now;

  for (int i = 0; i < N_JOINTS; i++)
  {
    if (current_deg[i] == target_deg[i]) continue;
    current_deg[i] += (target_deg[i] > current_deg[i]) ? 1 : -1;
    writeJoint(i, current_deg[i]);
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

  for (int i = 0; i < N_JOINTS; i++) writeJoint(i, START_DEG);

  Serial.println("Dumm-E ready: send 'base shoulder elbow wrist'");
}

void loop()
{
  readSerial();
  stepServos();
}
