#include <Arduino.h>
#include <ArduinoJson.h>
#include <HTTPClient.h>
#include <TFT_eSPI.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <time.h>

#if __has_include("ifs_device_config.h")
#include "ifs_device_config.h"
#else
#include "ifs_device_config.example.h"
#endif

static TFT_eSPI display;
static uint64_t displayedVersion = 0;
static unsigned long nextPoll = 0;
static unsigned long lastWifiAttempt = 0;
static bool clockStarted = false;
static bool offlineScreen = false;

static void showMessage(const char *message) {
    display.fillScreen(TFT_BLACK);
    display.setTextColor(TFT_WHITE, TFT_BLACK);
    display.setTextFont(2);
    display.setCursor(8, 12);
    display.println(message);
}

static void showOffline() {
    if (!offlineScreen) showMessage("Offline - check price");
    offlineScreen = true;
    displayedVersion = 0;
}

static void renderContent(JsonVariantConst content) {
    display.fillScreen(TFT_WHITE);
    display.setTextColor(TFT_BLACK, TFT_WHITE);
    display.setTextWrap(false);
    if (content.isNull()) {
        display.setTextFont(4);
        display.drawString("Unassigned", 8, 12);
        return;
    }

    String name = content["name"].as<String>();
    if (name.length() > 25) name = name.substring(0, 22) + "...";
    display.setTextFont(2);
    display.drawString(name, 8, 12);
    String availability = content["availability"].as<String>();
    if (availability == "sold" || availability == "hidden") {
        display.setTextFont(4);
        display.drawString(availability == "sold" ? "SOLD" : "HIDDEN", 8, 65);
        return;
    }
    uint64_t cents = content["price_cents"].as<uint64_t>();
    char price[32];
    snprintf(price, sizeof(price), "$%llu.%02u",
             static_cast<unsigned long long>(cents / 100), static_cast<unsigned>(cents % 100));
    display.setTextFont(4);
    display.drawString(price, 8, 65);
    display.setTextFont(2);
    display.drawString(availability == "reserved" ? "Reserved" : "Available", 8, 115);
    String condition = content["condition"].as<String>();
    condition.replace("_", " ");
    display.drawString(condition, 8, 145);
}

static bool renderImage(uint64_t version) {
    WiFiClientSecure client;
    client.setCACert(SERVER_CA_CERT);
    client.setTimeout(5000);
    HTTPClient http;
    char versionText[24];
    snprintf(versionText, sizeof(versionText), "%llu", static_cast<unsigned long long>(version));
    String url = String(SERVER_URL) + "/api/esl/device/image?version=" + versionText;
    if (!http.begin(client, url)) return false;
    http.setTimeout(10000);
    http.addHeader("Authorization", String("Bearer ") + DEVICE_TOKEN);
    if (http.GET() != HTTP_CODE_OK || http.getSize() != 320 * 240 * 2) {
        http.end();
        return false;
    }
    uint8_t bytes[640];
    uint16_t pixels[320];
    WiFiClient *stream = http.getStreamPtr();
    bool oldSwapBytes = display.getSwapBytes();
    display.setSwapBytes(true);
    for (int y = 0; y < 240; ++y) {
        if (stream->readBytes(bytes, sizeof(bytes)) != sizeof(bytes)) {
            display.setSwapBytes(oldSwapBytes);
            http.end();
            return false;
        }
        for (int x = 0; x < 320; ++x) {
            pixels[x] = (static_cast<uint16_t>(bytes[x * 2]) << 8) | bytes[x * 2 + 1];
        }
        display.pushImage(0, y, 320, 1, pixels);
    }
    display.setSwapBytes(oldSwapBytes);
    http.end();
    return true;
}

static bool pollServer() {
    WiFiClientSecure client;
    client.setCACert(SERVER_CA_CERT);
    HTTPClient http;
    String url = String(SERVER_URL) + "/api/esl/device/poll";
    if (!http.begin(client, url)) {
        Serial.println("Could not initialize HTTPS request");
        showOffline();
        return false;
    }
    http.setTimeout(28000);
    http.addHeader("Content-Type", "application/json");
    http.addHeader("Authorization", String("Bearer ") + DEVICE_TOKEN);
    StaticJsonDocument<96> report;
    if (displayedVersion) {
        report["displayed_version"] = displayedVersion;
        report["wait_version"] = displayedVersion;
    }
    String body;
    serializeJson(report, body);
    int status = http.POST(body);
    if (status != HTTP_CODE_OK) {
        Serial.printf("ESL server request failed: %d\n", status);
        http.end();
        showOffline();
        return false;
    }
    DynamicJsonDocument response(2048);
    DeserializationError error = deserializeJson(response, http.getStream());
    http.end();
    if (error || !response["version"].is<uint64_t>() ||
        (!response["content"].isNull() && response["content"]["image"] != true &&
         (!response["content"]["name"].is<const char *>() ||
          !response["content"]["condition"].is<const char *>() ||
          !response["content"]["price_cents"].is<uint64_t>() ||
          !response["content"]["availability"].is<const char *>()))) {
        Serial.println("Invalid ESL server response");
        showOffline();
        return false;
    }
    uint64_t version = response["version"].as<uint64_t>();
    if (version != displayedVersion) {
        if (response["content"]["image"].is<bool>() && response["content"]["image"].as<bool>()) {
            if (!renderImage(version)) {
                Serial.println("Could not retrieve display image");
                showOffline();
                return false;
            }
        } else {
            renderContent(response["content"]);
        }
        displayedVersion = version;
        offlineScreen = false;
    }
    return true;
}

void setup() {
    Serial.begin(115200);
    pinMode(TFT_BL, OUTPUT);
    digitalWrite(TFT_BL, HIGH);
    display.init();
    display.setRotation(1);
    showMessage("Connecting...");
    if (!WIFI_SSID[0] || !DEVICE_TOKEN[0] || !SERVER_CA_CERT[0] ||
        !String(SERVER_URL).startsWith("https://")) {
        showMessage("Configure secure credentials");
        Serial.println("Missing Wi-Fi, device or HTTPS CA configuration");
        return;
    }
    WiFi.mode(WIFI_STA);
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
}

void loop() {
    if (!WIFI_SSID[0] || !DEVICE_TOKEN[0] || !SERVER_CA_CERT[0] ||
        !String(SERVER_URL).startsWith("https://")) {
        delay(1000);
        return;
    }
    if (WiFi.status() != WL_CONNECTED) {
        showOffline();
        if (millis() - lastWifiAttempt >= 15000) {
            lastWifiAttempt = millis();
            WiFi.reconnect();
            Serial.println("Wi-Fi disconnected; retrying");
        }
        delay(100);
        return;
    }
    if (!clockStarted) {
        configTime(0, 0, "pool.ntp.org", "time.nist.gov");
        clockStarted = true;
    }
    if (time(nullptr) < 1700000000) {
        delay(250);
        return;
    }
    if (static_cast<long>(millis() - nextPoll) >= 0) {
        bool success = pollServer();
        nextPoll = millis() + (success ? 0 : 5000);
    }
    delay(50);
}
