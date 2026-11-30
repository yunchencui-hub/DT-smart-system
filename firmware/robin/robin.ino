// robin.ino - "Robin", a routine-aware care robot inspired by Tinybots' Tessa.
// Board: Arduino UNO R4 WiFi (an UNO WiFi Rev2 also compiles, but has no LED face).
//
// This sketch is the SENSING + ACTING edge of the smart system. It is deliberately "dumb":
// it measures, reports, and obeys. All decisions and all learning happen in the Python backend.
//
//  1. Samples sensors 10x per second: PIR motion (A1), light (A0), YES/NO buttons (D2/D3).
//  2. Every 2 s publishes one telemetry JSON message       -> robin/<id>/telemetry  (QoS 0)
//  3. Publishes button presses immediately                  -> robin/<id>/event      (QoS 1)
//  4. Obeys plain-text commands from the Python "brain"     <- robin/<id>/cmd
//        say <track> [ms]  play voice file NN and show the talking face for ms
//        ask <track> [ms]  same, then show the "ask" face until a button is pressed
//        face <mood>       happy | blink | talk | ask | concern | sleep | yes | no | offline
//        vol <0-30>        speaker volume
//        stop              stop audio
//        ping <token>      reply <token> on robin/<id>/pong (used to measure latency)
//  5. Stays alive on its own: reconnects WiFi/MQTT, retained "online" status + Last Will "offline",
//     and keeps button presses in a small queue while offline so answers are not lost.
//
// Testing without a network: set SECRET_WIFI_SSID to "" and type the same commands in the
// Serial Monitor (115200 baud, "Newline"). Extra commands for debugging: raw, help,
// probe (asks the voice module: drives, number of files, playing?), playnum <n> (play by copy order).

#include "arduino_secrets.h"
#include <ArduinoMqttClient.h>
#if defined(ARDUINO_UNOWIFIR4)
  #include <WiFiS3.h>
  #include "Arduino_LED_Matrix.h"
  #define HAS_MATRIX 1
#else
  #include <WiFiNINA.h>
  #define HAS_MATRIX 0
#endif
#include <EEPROM.h>
#include "voice.h"
#include "face.h"

#define FIRMWARE_VERSION "1.0.4"  // 1.0.4: buttons via pin interrupt (a press during the WiFi reconnect wait was lost) + check mark also while offline. 1.0.3: boot id = EEPROM counter (a random id repeated, so the backend dropped every message). 1.0.2: waits up to 15 s for an IP (phone hotspots are slow). 1.0.1: voice.h asks for "/01*MP3" (the module ignores "/01*")

// ---------- Pins ----------
const uint8_t PIN_LIGHT   = A0;  // LDR voltage divider: brighter room -> higher value
const uint8_t PIN_PIR     = A1;  // PIR output is 3.3 V, read as ANALOG (see docs/04_assembly.md)
const uint8_t PIN_BTN_YES = 2;   // green button to GND, internal pull-up -> pressed = LOW
const uint8_t PIN_BTN_NO  = 3;   // red button to GND, internal pull-up -> pressed = LOW
// D0 (RX) / D1 (TX) = Serial1 -> DFR0534 voice module

// ---------- Tunables ----------
const unsigned long SAMPLE_MS        = 100;   // sensor sampling period (10 Hz)
const unsigned long PUBLISH_MS       = 2000;  // telemetry period
const int           PIR_THRESHOLD    = 400;   // 0-1023: PIR HIGH (3.3 V) reads ~675, LOW ~0
const unsigned long DEBOUNCE_MS      = 40;    // button contacts bounce for a few ms
const unsigned long RECONNECT_MS     = 5000;  // wait between reconnect attempts
const unsigned long DHCP_WAIT_MS     = 15000; // after joining WiFi, wait this long for an IP address
const unsigned long LINK_CHECK_MS    = 1000;  // how often we ask "are we still online?"
const unsigned long KEEPALIVE_MS     = 15000; // broker declares us dead after ~1.5x this
const uint8_t       DEFAULT_VOLUME   = 30;    // 0-30, max. Pops/crackle or resets while talking? Go lower (docs/04: <= 22)

// ---------- Objects ----------
WiFiClient wifiClient;
MqttClient mqtt(wifiClient);
Voice voice(Serial1);
#if HAS_MATRIX
ArduinoLEDMatrix matrix;
#endif

String topicTelemetry, topicEvent, topicStatus, topicCmd, topicPong;
unsigned long bootId;                // new number per power-up (EEPROM counter, see nextBootId)

// ---------- Connection state ----------
const bool NETWORK_ENABLED = strlen(SECRET_WIFI_SSID) > 0;  // "" = offline test mode
bool online = false;
unsigned long lastLinkCheck = 0, lastReconnectTry = 0;
bool triedOnce = false;

// ---------- Telemetry accumulators (reset every PUBLISH_MS) ----------
unsigned long seq = 0;
unsigned long lastSample = 0, lastPublish = 0;
uint16_t samples = 0, pirHighSamples = 0, pirEdges = 0;
uint32_t lightSum = 0;
bool lastPir = false;

// ---------- Commands (copied in the MQTT callback, executed in loop) ----------
char cmdBuffer[64];
bool cmdReady = false;
char serialLine[64];
uint8_t serialLen = 0;

// ---------- Face ----------
Mood baseMood = HAPPY, overlayMood = HAPPY, shownMood = MOOD_COUNT;
unsigned long overlayUntil = 0, nextBlink = 0;
bool askAfterTalk = false;

// ---------- Buttons ----------
// Presses are caught by a pin interrupt, not by polling in loop(): WiFi.begin(), mqtt.connect() and
// the reconnect waits block loop() for up to ~20 s while the WiFi is gone, and a polled press in that
// time was never seen (TEST-06, 1 Dec 2026). The interrupt runs even inside those library calls.
struct Button {
  uint8_t pin;
  const char *name;
  Mood feedback;
};
Button buttons[] = {
  {PIN_BTN_YES, "yes", YES},
  {PIN_BTN_NO,  "no",  NO},
};
const uint8_t BTN_COUNT = 2;
const uint8_t PRESS_SLOTS = 4;                     // presses kept per button until loop() handles them
volatile unsigned long btnEdgeAt[BTN_COUNT] = {0, 0};   // time of the last edge (any direction)
volatile bool btnDown[BTN_COUNT] = {false, false};      // debounced state as the interrupt sees it
volatile unsigned long btnPressAt[BTN_COUNT][PRESS_SLOTS];
volatile uint8_t btnPressCount[BTN_COUNT] = {0, 0};

// ---------- Offline event queue (ring buffer) ----------
struct PendingEvent {
  unsigned long eseq;
  unsigned long ms;
  char type[8];
  char value[8];
};
const uint8_t QUEUE_SIZE = 8;
PendingEvent eventQueue[QUEUE_SIZE];
uint8_t queueHead = 0, queueCount = 0;
unsigned long eventSeq = 0;

// =====================================================================================
// Boot id = a counter in EEPROM, +1 on every power-up, so it never repeats. It used to be
// random(1, 1000000) seeded with analogRead(A2) ^ micros(), but micros() is almost the same on
// every start and a floating pin gives few values: on 29 Nov 2026 id 323171 (first used on 28 Oct)
// came back and the backend's UNIQUE(device, boot, seq) dropped every message as a duplicate.
// The counter starts above 1,000,000, so it can't equal an old random id already in the database.
// (Defined here, below the structs: the IDE puts its auto-prototypes before the FIRST function.)
const int BOOT_COUNTER_ADDR = 0;
const unsigned long BOOT_COUNTER_START = 1000000UL;

unsigned long nextBootId() {
  unsigned long n;
  EEPROM.get(BOOT_COUNTER_ADDR, n);
  if (n < BOOT_COUNTER_START || n == 0xFFFFFFFFUL) n = BOOT_COUNTER_START;  // first run / erased EEPROM
  n++;
  EEPROM.put(BOOT_COUNTER_ADDR, n);   // one write per power-up: far below the flash's wear limit
  return n;
}

// Button interrupt (CHANGE). Contacts bounce: one press gives a burst of edges a few ms apart.
// Only the FIRST edge after a quiet spell of DEBOUNCE_MS is a real change, and real changes
// alternate down, up, down... so we flip btnDown on each one and record the time of every "down".
void onButtonEdge(uint8_t i) {
  unsigned long t = millis();
  if (t - btnEdgeAt[i] >= DEBOUNCE_MS) {
    btnDown[i] = !btnDown[i];
    if (btnDown[i] && btnPressCount[i] < PRESS_SLOTS) btnPressAt[i][btnPressCount[i]++] = t;
  }
  btnEdgeAt[i] = t;
}
void onYesEdge() { onButtonEdge(0); }
void onNoEdge()  { onButtonEdge(1); }

void setup() {
  Serial.begin(115200);
  delay(1500);
  Serial.println(F("\nRobin firmware " FIRMWARE_VERSION));

  pinMode(PIN_BTN_YES, INPUT_PULLUP);
  pinMode(PIN_BTN_NO, INPUT_PULLUP);
  attachInterrupt(digitalPinToInterrupt(PIN_BTN_YES), onYesEdge, CHANGE);
  attachInterrupt(digitalPinToInterrupt(PIN_BTN_NO), onNoEdge, CHANGE);

  randomSeed(analogRead(A2) ^ micros());   // still used for the face's blink timing
  bootId = nextBootId();
  Serial.print(F("[boot] id ")); Serial.println(bootId);

  String base = String("robin/") + SECRET_DEVICE_ID;
  topicTelemetry = base + "/telemetry";
  topicEvent     = base + "/event";
  topicStatus    = base + "/status";
  topicCmd       = base + "/cmd";
  topicPong      = base + "/pong";

#if HAS_MATRIX
  matrix.begin();
#endif
  drawFace(OFFLINE);

  Serial1.begin(9600);  // DFR0534 voice module
  delay(500);           // give the module time to boot
  voice.setVolume(DEFAULT_VOLUME);
  voice.playTrack(1);   // "Hello, I'm Robin": an audible self-test on every boot

  mqtt.onMessage(onMqttMessage);
  sendEvent("boot", FIRMWARE_VERSION);  // queued until we are online
  if (!NETWORK_ENABLED) Serial.println(F("Offline test mode: type 'help' in the Serial Monitor."));
}

void loop() {
  unsigned long now = millis();

  keepConnected(now);
  mqtt.poll();  // receive commands + send MQTT keep-alive pings

  if (cmdReady) {
    handleCommand(cmdBuffer);
    cmdReady = false;
  }
  readSerialCommand();
  if (now - lastSample >= SAMPLE_MS) {
    lastSample = now;
    sampleSensors();
  }
  handleButtons();
  if (now - lastPublish >= PUBLISH_MS) {
    lastPublish = now;
    publishTelemetry();
  }
  updateFace(now);
}

// =====================================================================================
// Connectivity
// =====================================================================================
void keepConnected(unsigned long now) {
  if (!NETWORK_ENABLED) return;
  if (now - lastLinkCheck < LINK_CHECK_MS) return;
  lastLinkCheck = now;

  online = (WiFi.status() == WL_CONNECTED) && mqtt.connected();
  if (online) return;
  if (triedOnce && now - lastReconnectTry < RECONNECT_MS) return;
  triedOnce = true;
  lastReconnectTry = now;

  if (WiFi.status() != WL_CONNECTED) {
    Serial.print(F("[wifi] connecting to "));
    Serial.println(SECRET_WIFI_SSID);
    WiFi.begin(SECRET_WIFI_SSID, SECRET_WIFI_PASS);  // blocks a few seconds

    // Give the connection up to 20 s to come up. While this waits, loop() is paused
    // (buttons, faces and telemetry), so it only happens while Robin is offline anyway.
    unsigned long start = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - start < 20000) {
      waitHandlingButtons(500);
    }
    if (WiFi.status() != WL_CONNECTED) {
      Serial.println(F("[wifi] failed, will retry"));
      return;
    }

    // Connected is not enough: right after joining, the board still has 0.0.0.0 until the
    // router (or phone hotspot, which can be slow) hands out an address (DHCP). So WAIT for it,
    // instead of giving up at once (1.0.1 gave up at once and looped forever on a phone hotspot).
    IPAddress ip = WiFi.localIP();
    start = millis();
    while (ip == IPAddress(0, 0, 0, 0) && millis() - start < DHCP_WAIT_MS) {
      waitHandlingButtons(250);
      ip = WiFi.localIP();
    }
    Serial.print(F("[wifi] connected, IP "));
    Serial.println(ip);
    if (ip == IPAddress(0, 0, 0, 0)) {
      Serial.println(F("[wifi] no address from the router/hotspot after 15 s, resetting WiFi, will retry"));
      WiFi.disconnect();
      WiFi.end();   // a clean restart of the WiFi chip; a plain disconnect could leave it stuck at 0.0.0.0
      return;
    }
  }
  online = connectMqtt();
}

bool connectMqtt() {
  Serial.print(F("[mqtt] connecting to "));
  Serial.print(SECRET_MQTT_HOST);
  Serial.print(':');
  Serial.println(SECRET_MQTT_PORT);

  mqtt.setId(SECRET_DEVICE_ID);
  if (strlen(SECRET_MQTT_USER) > 0) mqtt.setUsernamePassword(SECRET_MQTT_USER, SECRET_MQTT_PASS);
  mqtt.setKeepAliveInterval(KEEPALIVE_MS);
  mqtt.setConnectionTimeout(5000);

  // Last Will: if we vanish (power cut, WiFi gone), the BROKER publishes "offline" for us.
  mqtt.beginWill(topicStatus, true, 1);
  mqtt.print("offline");
  mqtt.endWill();

  if (!mqtt.connect(SECRET_MQTT_HOST, SECRET_MQTT_PORT)) {
    Serial.print(F("[mqtt] failed, error "));
    Serial.println(mqtt.connectError());
    return false;
  }
  mqtt.subscribe(topicCmd, 1);
  publish(topicStatus, "online", true, 1);
  Serial.println(F("[mqtt] connected"));
  flushEventQueue();
  return true;
}

bool publish(const String &topic, const char *payload, bool retain, uint8_t qos) {
  if (!mqtt.connected()) return false;
  if (!mqtt.beginMessage(topic, (unsigned long)strlen(payload), retain, qos)) return false;
  mqtt.print(payload);
  return mqtt.endMessage() == 1;
}

// Runs inside mqtt.poll(). We only copy the text here and act on it later in loop().
void onMqttMessage(int size) {
  (void)size;
  int n = 0;
  while (mqtt.available() && n < (int)sizeof(cmdBuffer) - 1) cmdBuffer[n++] = (char)mqtt.read();
  cmdBuffer[n] = '\0';
  while (mqtt.available()) mqtt.read();  // drop anything too long
  cmdReady = true;
}

// =====================================================================================
// Commands from the brain
// =====================================================================================
void handleCommand(char *text) {
  Serial.print(F("[cmd] "));
  Serial.println(text);

  char *cmd = strtok(text, " ");
  char *arg1 = strtok(NULL, " ");
  char *arg2 = strtok(NULL, " ");
  if (cmd == NULL) return;

  if (strcmp(cmd, "say") == 0 || strcmp(cmd, "ask") == 0) {
    int track = arg1 ? atoi(arg1) : 0;
    if (track < 1 || track > 99) return;
    unsigned long talkMs = arg2 ? strtoul(arg2, NULL, 10) : 3000;
    voice.playTrack(track);
    showOverlay(TALK, talkMs);
    askAfterTalk = (cmd[0] == 'a');
  } else if (strcmp(cmd, "face") == 0 && arg1) {
    Mood mood = moodFromName(arg1);
    if (mood != MOOD_COUNT) {
      baseMood = mood;
      overlayUntil = 0;
    }
  } else if (strcmp(cmd, "vol") == 0 && arg1) {
    voice.setVolume(atoi(arg1));
  } else if (strcmp(cmd, "stop") == 0) {
    voice.stop();
    overlayUntil = 0;
  } else if (strcmp(cmd, "ping") == 0) {
    publish(topicPong, arg1 ? arg1 : "", false, 0);
  } else if (strcmp(cmd, "raw") == 0) {
    printRawReadings();
  } else if (strcmp(cmd, "probe") == 0) {
    probeVoice();
  } else if (strcmp(cmd, "playnum") == 0 && arg1) {
    voice.playNumber(atoi(arg1));
  } else if (strcmp(cmd, "help") == 0) {
    Serial.println(F("Commands: say <n> [ms] | ask <n> [ms] | face <mood> | vol <0-30> | stop | raw | probe | playnum <n>"));
    Serial.println(F("Moods: happy blink talk ask concern sleep yes no offline"));
  }
}

// Same commands, typed in the Serial Monitor (line ending: "Newline").
void readSerialCommand() {
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\r') continue;
    if (c == '\n') {
      serialLine[serialLen] = '\0';
      if (serialLen > 0) handleCommand(serialLine);
      serialLen = 0;
    } else if (serialLen < sizeof(serialLine) - 1) {
      serialLine[serialLen++] = c;
    }
  }
}

// Asks the voice module three questions and prints its raw answers in hex.
// No answer at all = the module doesn't hear us or we don't hear it (power, T/R wiring, 1 kOhm).
void probeVoice() {
  const uint8_t questions[] = {0x09, 0x0C, 0x01};
  const char *names[] = {"drives", "files", "state"};
  for (uint8_t q = 0; q < 3; q++) {
    uint8_t reply[8];
    uint8_t n = voice.query(questions[q], reply, sizeof(reply));
    Serial.print(F("[probe] "));
    Serial.print(names[q]);
    Serial.print(F(": "));
    if (n == 0) Serial.print(F("no answer"));
    for (uint8_t i = 0; i < n; i++) {
      if (reply[i] < 0x10) Serial.print('0');
      Serial.print(reply[i], HEX);
      Serial.print(' ');
    }
    Serial.println();
  }
}

// 2 seconds of raw ADC values: use this to check the wiring and the PIR threshold.
void printRawReadings() {
  for (int i = 0; i < 20; i++) {
    Serial.print(F("pir_raw="));
    Serial.print(analogRead(PIN_PIR));
    Serial.print(F(" (HIGH if > "));
    Serial.print(PIR_THRESHOLD);
    Serial.print(F(")  light_raw="));
    Serial.print(analogRead(PIN_LIGHT));
    Serial.print(F("  yes="));
    Serial.print(digitalRead(PIN_BTN_YES) == LOW ? F("pressed") : F("-"));
    Serial.print(F("  no="));
    Serial.println(digitalRead(PIN_BTN_NO) == LOW ? F("pressed") : F("-"));
    delay(100);
  }
}

// =====================================================================================
// Sensors
// =====================================================================================
void sampleSensors() {
  bool pir = analogRead(PIN_PIR) > PIR_THRESHOLD;
  if (pir && !lastPir) pirEdges++;  // rising edge = a new movement was detected
  if (pir) pirHighSamples++;
  lastPir = pir;

  lightSum += analogRead(PIN_LIGHT);
  samples++;
}

void publishTelemetry() {
  if (samples == 0) return;
  char json[160];
  snprintf(json, sizeof(json),
           "{\"boot\":%lu,\"seq\":%lu,\"ms\":%lu,\"n\":%u,\"pir\":%d,\"edges\":%u,"
           "\"high_ms\":%lu,\"light\":%lu,\"rssi\":%ld}",
           bootId, seq, millis(), samples, lastPir ? 1 : 0, pirEdges,
           (unsigned long)pirHighSamples * SAMPLE_MS, (unsigned long)(lightSum / samples),
           // Only ask the WiFi chip when connected. In offline test mode nothing ever starts the chip
           // (modem.begin()), and WiFi.RSSI() does not start it itself, so it would wait its full 10 s
           // timeout on every call, freezing loop() (buttons, faces, Serial).
           online ? (long)WiFi.RSSI() : 0L);
  seq++;  // counts up even when sending fails, so the backend can measure message loss
  bool sent = publish(topicTelemetry, json, false, 0);
  Serial.print(sent ? F("[tx] ") : F("[tx-failed] "));
  Serial.println(json);

  samples = pirHighSamples = pirEdges = 0;
  lightSum = 0;
}

// Hands the presses the interrupt recorded to the rest of the program (event + face).
void handleButtons() {
  for (uint8_t i = 0; i < BTN_COUNT; i++) {
    unsigned long times[PRESS_SLOTS];
    uint8_t n;
    noInterrupts();
    n = btnPressCount[i];
    for (uint8_t k = 0; k < n; k++) times[k] = btnPressAt[i][k];
    btnPressCount[i] = 0;
    // Resync: if a very short tap hid its release inside the bounce window, the flip-flop can
    // stay "down". After 200 ms without edges the pin level is the truth.
    bool level = (digitalRead(buttons[i].pin) == LOW);
    if (millis() - btnEdgeAt[i] > 200 && btnDown[i] != level) btnDown[i] = level;
    interrupts();
    for (uint8_t k = 0; k < n; k++) onButtonPressed(buttons[i], times[k]);
  }
}

// Used instead of delay() in the reconnect waits, so a press there gets its check mark at once.
void waitHandlingButtons(unsigned long ms) {
  unsigned long start = millis();
  while (millis() - start < ms) {
    handleButtons();
    updateFace(millis());
    delay(20);
  }
}

void onButtonPressed(Button &b, unsigned long pressedAt) {
  Serial.print(F("[button] "));
  Serial.println(b.name);
  showOverlay(b.feedback, 1500);  // instant local feedback: check mark or cross (also while offline)
  askAfterTalk = false;
  if (baseMood == ASK) baseMood = HAPPY;
  sendEventAt("button", b.name, pressedAt);  // the press time, not "now": loop() may have been blocked
}

// =====================================================================================
// Events (QoS 1, queued while offline)
// =====================================================================================
void sendEvent(const char *type, const char *value) {
  sendEventAt(type, value, millis());
}

void sendEventAt(const char *type, const char *value, unsigned long happenedAt) {
  PendingEvent e;
  e.eseq = ++eventSeq;
  e.ms = happenedAt;
  strncpy(e.type, type, sizeof(e.type) - 1);
  e.type[sizeof(e.type) - 1] = '\0';
  strncpy(e.value, value, sizeof(e.value) - 1);
  e.value[sizeof(e.value) - 1] = '\0';
  if (!publishEvent(e)) enqueueEvent(e);
}

bool publishEvent(const PendingEvent &e) {
  char json[140];
  // age_ms = how long ago it happened, so the backend can reconstruct the real time
  snprintf(json, sizeof(json),
           "{\"boot\":%lu,\"eseq\":%lu,\"ms\":%lu,\"age_ms\":%lu,\"type\":\"%s\",\"value\":\"%s\"}",
           bootId, e.eseq, e.ms, millis() - e.ms, e.type, e.value);
  return publish(topicEvent, json, false, 1);
}

void enqueueEvent(const PendingEvent &e) {
  if (queueCount == QUEUE_SIZE) {  // full: forget the oldest
    queueHead = (queueHead + 1) % QUEUE_SIZE;
    queueCount--;
  }
  eventQueue[(queueHead + queueCount) % QUEUE_SIZE] = e;
  queueCount++;
  Serial.print(F("[queue] events waiting: "));
  Serial.println(queueCount);
}

void flushEventQueue() {
  while (queueCount > 0 && publishEvent(eventQueue[queueHead])) {
    queueHead = (queueHead + 1) % QUEUE_SIZE;
    queueCount--;
  }
}

// =====================================================================================
// Face
// =====================================================================================
void showOverlay(Mood mood, unsigned long ms) {
  overlayMood = mood;
  overlayUntil = millis() + ms;
}

void updateFace(unsigned long now) {
  Mood mood;
  bool overlayActive = overlayUntil != 0 && (long)(now - overlayUntil) < 0;
  if (overlayActive && (overlayMood == YES || overlayMood == NO)) {
    mood = overlayMood;   // a press always gets its check mark / cross, also while offline
  } else if (NETWORK_ENABLED && !online) {
    mood = OFFLINE;
  } else if (overlayActive) {
    mood = overlayMood;
  } else {
    if (overlayUntil != 0) {  // an overlay just ended
      overlayUntil = 0;
      if (askAfterTalk) {
        baseMood = ASK;
        askAfterTalk = false;
      }
    }
    mood = baseMood;
    if (mood == HAPPY) {  // blink like Tessa: 150 ms every 3-6 s
      long sinceBlink = (long)(now - nextBlink);
      if (sinceBlink >= 150) nextBlink = now + random(3000, 6000);
      else if (sinceBlink >= 0) mood = BLINK;
    }
  }
  if (mood != shownMood) {
    drawFace(mood);
    shownMood = mood;
  }
}

void drawFace(Mood mood) {
#if HAS_MATRIX
  static uint8_t frame[8][12];  // the library wants a writable buffer, FACES is read-only
  memcpy(frame, FACES[mood], sizeof(frame));
  matrix.renderBitmap(frame, 8, 12);
#else
  (void)mood;
#endif
}
