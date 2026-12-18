#pragma once

// ===== Red y servidor =====
static const char WIFI_SSID[] = "DESKTOP-IESAF5D 8677";
static const char WIFI_PASSWORD[] = "j)1M7351";
static const char STREAM_URL[] = "http://192.168.1.100:8080/musica/ruta";

// Nombre Bluetooth mostrado por la bocina.
static const char BT_DEVICE_NAME[] = "EP0392";

// ===== Pines =====
static const uint8_t PIN_BUTTON = 32;
static const uint8_t PIN_LED = 14;

// La botonera activa la señal a 3.3 V. Para modulo activo en bajo,
// cambia INPUT_PULLDOWN por INPUT_PULLUP y ACTIVE_LEVEL_LOW a true.
static const bool BUTTON_ACTIVE_HIGH = true;

