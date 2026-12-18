#include <Arduino.h>
#include <WiFi.h>
#include <HTTPClient.h>
#include <WiFiClient.h>
#include <LittleFS.h>

#include "BluetoothA2DPSource.h"
#include "AudioFileSourceHTTPStream.h"
#include "AudioFileSourceLittleFS.h"
#include "AudioGeneratorMP3.h"
#include "AudioOutput.h"

#include "../config.h"

// La particion del lector BT puede pedir frames; el anillo se llena aqui
// y se vacia desde el callback A2DP. No imprimas ni llames a FS en el callback.
static const size_t PCM_RING_SIZE = 8192;

class PcmRing {
public:
    void clear() {
        portENTER_CRITICAL(&mux);
        readPos = writePos = count = 0;
        portEXIT_CRITICAL(&mux);
    }

    size_t push(const uint8_t* data, size_t len) {
        portENTER_CRITICAL(&mux);
        size_t n = min(len, PCM_RING_SIZE - count);
        for (size_t i = 0; i < n; ++i) {
            buffer[writePos] = data[i];
            writePos = (writePos + 1) % PCM_RING_SIZE;
        }
        count += n;
        portEXIT_CRITICAL(&mux);
        return n;
    }

    size_t pop(uint8_t* data, size_t len) {
        portENTER_CRITICAL(&mux);
        size_t n = min(len, count);
        for (size_t i = 0; i < n; ++i) {
            data[i] = buffer[readPos];
            readPos = (readPos + 1) % PCM_RING_SIZE;
        }
        count -= n;
        portEXIT_CRITICAL(&mux);
        return n;
    }

private:
    uint8_t buffer[PCM_RING_SIZE];
    size_t readPos = 0;
    size_t writePos = 0;
    size_t count = 0;
    portMUX_TYPE mux = portMUX_INITIALIZER_UNLOCKED;
};

PcmRing pcmRing;

int32_t btDataCallback(uint8_t* data, int32_t len) {
    size_t got = pcmRing.pop(data, static_cast<size_t>(len));
    if (got < static_cast<size_t>(len)) {
        memset(data + got, 0, static_cast<size_t>(len) - got);
    }
    return len;
}

BluetoothA2DPSource a2dp;

class PcmOutput : public AudioOutput {
public:
    bool begin() override { return true; }
    bool stop() override { pcmRing.clear(); return true; }

    bool ConsumeSample(int16_t sample[2]) override {
        if (paused) return true;
        uint8_t pcm[4] = {
            static_cast<uint8_t>(sample[0] & 0xff),
            static_cast<uint8_t>((sample[0] >> 8) & 0xff),
            static_cast<uint8_t>(sample[1] & 0xff),
            static_cast<uint8_t>((sample[1] >> 8) & 0xff)
        };
        pcmRing.push(pcm, sizeof(pcm));
        lastPcmMs = millis();
        return true;
    }

    bool paused = false;
    uint32_t lastPcmMs = 0;
};

PcmOutput pcmOutput;
AudioGeneratorMP3* mp3 = nullptr;
AudioFileSource* source = nullptr;

enum class SourceMode : uint8_t { SERVER, LITTLEFS };

SourceMode sourceMode = SourceMode::SERVER;
bool paused = false;
bool btConnected = false;
bool serverReady = false;
bool localReady = false;
bool serverProbeInProgress = false;
uint32_t serverProbeStarted = 0;
uint32_t lastServerProbe = 0;
uint32_t lastLocalWatchdog = 0;
uint32_t localTrackIndex = 0;
uint32_t serverStartMs = 0;

// ================= LED =================
void updateLed(uint32_t now) {
    static uint32_t phaseStart = 0;
    static bool phaseOn = true;
    uint32_t interval = 0;

    // Pausa: LED apagado.
    if (paused) {
        digitalWrite(PIN_LED, LOW);
        return;
    }

    // Parpadeo rapido mientras se busca/conecta Bluetooth.
    if (!btConnected) {
        interval = 200;
    }
    // Servidor disponible: encendido fijo.
    else if (sourceMode == SourceMode::SERVER && serverReady) {
        digitalWrite(PIN_LED, HIGH);
        phaseStart = now;
        phaseOn = true;
        return;
    }
    // Respaldo LittleFS: parpadeo lento.
    else if (sourceMode == SourceMode::LITTLEFS && localReady) {
        interval = 1000;
    }
    // Estado sin fuente valida: también apagado/seguro.
    else {
        digitalWrite(PIN_LED, LOW);
        return;
    }

    if (now - phaseStart >= interval) {
        phaseStart = now;
        phaseOn = !phaseOn;
    }
    digitalWrite(PIN_LED, phaseOn ? HIGH : LOW);
}

// ================= Archivos =================
void stopDecoder() {
    if (mp3) {
        mp3->stop();
        delete mp3;
        mp3 = nullptr;
    }
    if (source) {
        delete source;
        source = nullptr;
    }
    pcmRing.clear();
}

bool nameIsMp3(const char* name) {
    if (!name) return false;
    String s(name);
    s.toLowerCase();
    return s.endsWith(".mp3");
}

uint32_t countLocalMp3() {
    if (!LittleFS.exists("/")) return 0;
    File dir = LittleFS.open("/");
    if (!dir) return 0;
    uint32_t count = 0;
    for (;;) {
        File f = dir.openNextFile();
        if (!f) break;
        if (!f.isDirectory() && nameIsMp3(f.name())) ++count;
        f.close();
    }
    dir.close();
    return count;
}

String findLocalTrack(uint32_t index) {
    uint32_t count = countLocalMp3();
    if (!count) return String();
    index %= count;

    File dir = LittleFS.open("/");
    if (!dir) return String();

    uint32_t seen = 0;
    String result;
    for (;;) {
        File f = dir.openNextFile();
        if (!f) break;
        if (!f.isDirectory() && nameIsMp3(f.name())) {
            if (seen == index) {
                result = f.name();
                if (!result.startsWith("/")) result = "/" + result;
                f.close();
                break;
            }
            ++seen;
        }
        f.close();
    }
    dir.close();
    return result;
}

bool startLittleFsMode() {
    stopDecoder();
    String path = findLocalTrack(localTrackIndex);
    if (path.isEmpty()) {
        localReady = false;
        Serial.println("LittleFS: no se encontraron MP3");
        return false;
    }

    localReady = true;
    source = new AudioFileSourceLittleFS(path.c_str());
    mp3 = new AudioGeneratorMP3();
    if (!mp3->begin(source, &pcmOutput)) {
        Serial.printf("LittleFS: no se pudo decodificar %s\n", path.c_str());
        stopDecoder();
        localReady = false;
        return false;
    }
    Serial.printf("LittleFS: %s\n", path.c_str());
    return true;
}

bool startServerMode() {
    stopDecoder();
    pcmOutput.lastPcmMs = 0;
    serverStartMs = millis();
    source = new AudioFileSourceHTTPStream(STREAM_URL);
    mp3 = new AudioGeneratorMP3();
    if (!mp3->begin(source, &pcmOutput)) {
        Serial.println("Servidor: no se pudo iniciar decodificador");
        stopDecoder();
        return false;
    }
    Serial.println("Servidor: reproduccion iniciada");
    return true;
}

// ================= Red =================
bool probeServer() {
    if (WiFi.status() != WL_CONNECTED) return false;

    WiFiClient client;
    client.setTimeout(5000);
    HTTPClient http;
    http.setTimeout(5000);
    http.setReuse(false);
    if (!http.begin(client, STREAM_URL)) return false;

    int code = http.sendRequest("HEAD");
    if (code < 0 || code == 405 || code == 501) {
        http.end();
        if (!http.begin(client, STREAM_URL)) return false;
        http.addHeader("Range", "bytes=0-0");
        code = http.GET();
    }
    http.end();

    return code == 200 || code == 206 ||
           (code >= 300 && code < 400);
}

void switchToServer() {
    sourceMode = SourceMode::SERVER;
    serverReady = probeServer();
    if (serverReady) {
        paused = false;
        startServerMode();
    } else {
        sourceMode = SourceMode::LITTLEFS;
        localReady = countLocalMp3() > 0;
        if (localReady) startLittleFsMode();
    }
}

void switchToLittleFs() {
    sourceMode = SourceMode::LITTLEFS;
    localReady = countLocalMp3() > 0;
    if (localReady) startLittleFsMode();
}

// ================= Boton =================
enum class ButtonState : uint8_t { IDLE, DOWN, WAIT_SECOND, UP };

ButtonState buttonState = ButtonState::IDLE;
uint32_t buttonDownMs = 0;
uint32_t buttonUpMs = 0;
bool buttonLastStable = false;
bool buttonPrevious = false;

bool rawButton() {
    bool raw = digitalRead(PIN_BUTTON);
    return BUTTON_ACTIVE_HIGH ? raw : !raw;
}

void onSingleClick() {
    if (sourceMode == SourceMode::LITTLEFS) {
        uint32_t count = countLocalMp3();
        if (count) {
            localTrackIndex = (localTrackIndex + 1) % count;
            paused = false;
            startLittleFsMode();
        }
    } else {
        switchToServer();
    }
}

void onDoubleClick() {
    paused = !paused;
    pcmOutput.paused = paused;
    if (paused) {
        pcmRing.clear();
    }
    Serial.printf("Reproduccion: %s\n", paused ? "PAUSA" : "NORMAL");
}

void onHold() {
    if (sourceMode == SourceMode::SERVER) {
        Serial.println("Boton: forzar LittleFS");
        switchToLittleFs();
    } else {
        Serial.println("Boton: forzar servidor");
        switchToServer();
    }
}

void handleButton(uint32_t now) {
    static bool stable = false;
    static uint32_t lastChange = 0;
    bool reading = rawButton();

    if (reading != buttonPrevious) {
        buttonPrevious = reading;
        lastChange = now;
    }
    if (now - lastChange < 30) return;

    if (buttonState == ButtonState::WAIT_SECOND &&
        !stable && now - buttonUpMs >= 320) {
        onSingleClick();
        buttonState = ButtonState::IDLE;
    }

    if (reading == stable) {
        if (buttonState == ButtonState::DOWN &&
            now - buttonDownMs >= 2000) {
            onHold();
            buttonState = ButtonState::UP;
        }
        return;
    }

    stable = reading;
    if (stable) {
        if (buttonState == ButtonState::WAIT_SECOND &&
            now - buttonUpMs < 320) {
            onDoubleClick();
            buttonState = ButtonState::UP;
        } else {
            buttonDownMs = now;
            buttonState = ButtonState::DOWN;
        }
    } else if (buttonState == ButtonState::DOWN) {
        if (now - buttonDownMs < 2000) {
            buttonUpMs = now;
            buttonState = ButtonState::WAIT_SECOND;
        } else {
            buttonState = ButtonState::UP;
        }
    }
}

// ================= Setup y loop =================
void setup() {
    Serial.begin(115200);

    pinMode(PIN_LED, OUTPUT);
    digitalWrite(PIN_LED, LOW);

    pinMode(PIN_BUTTON, BUTTON_ACTIVE_HIGH ? INPUT_PULLDOWN : INPUT_PULLUP);
    buttonPrevious = rawButton();

    if (!LittleFS.begin(true)) {
        Serial.println("Error montando LittleFS");
    } else {
        localReady = countLocalMp3() > 0;
        Serial.printf("LittleFS OK, MP3: %u\n", countLocalMp3());
    }

    a2dp.set_auto_reconnect(true);
    a2dp.start(BT_DEVICE_NAME, btDataCallback);

    WiFi.mode(WIFI_STA);
    WiFi.setSleep(false);
    WiFi.persistent(false);
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);

    switchToServer();
}

void loop() {
    uint32_t now = millis();

    btConnected = a2dp.is_connected();
    handleButton(now);
    updateLed(now);

    // Mientras se usa el modo servidor, comprobar perdida de red cada 30 s.
    if (sourceMode == SourceMode::SERVER &&
        now - lastServerProbe >= 30000) {
        lastServerProbe = now;
        serverReady = probeServer();
        if (!serverReady) {
            Serial.println("Servidor no disponible: cambio a LittleFS");
            switchToLittleFs();
        }
    }

    if (!paused && mp3) {
        if (!mp3->loop()) {
            stopDecoder();
            if (sourceMode == SourceMode::SERVER) {
                serverReady = probeServer();
                if (!serverReady) switchToLittleFs();
                else startServerMode();
            } else {
                uint32_t count = countLocalMp3();
                if (count) {
                    localTrackIndex = (localTrackIndex + 1) % count;
                    startLittleFsMode();
                }
            }
        }
    }

    // Watchdog: si el flujo HTTP deja de producir PCM, usar respaldo.
    if (sourceMode == SourceMode::SERVER && mp3) {
        bool noPcm = pcmOutput.lastPcmMs == 0
            ? (now - serverStartMs > 10000)
            : (now - pcmOutput.lastPcmMs > 10000);
        if (!paused && noPcm) {
            Serial.println("Watchdog HTTP: cambio a LittleFS");
            switchToLittleFs();
        }
    }
}

