# Phone Bridge — Uzaktan Android Cihaz & Canlı Ses Kontrolü

Tarayıcı üzerinden USB veya Wi-Fi ile bağlı Android telefonları düşük gecikmeyle görüntüleme, gerçek zamanlı dokunma/gesture ile kontrol etme ve canlı ses (Medya + Rootlu cihazlarda `VOICE_CALL` GSM/VoLTE çağrı sesi) dinleme aracı.

## Özellikler
- **Canlı Ekran Akışı (H.264 / `scrcpy-server`):** USB'de Ultra `1024p` (45 FPS), Wi-Fi'da sinyal gecikmesine (RTT) göre otomatik uyarlanan responsive kalite (`HD 960p` / `800p` / `640p`) + manuel seçim.
- **Gerçek Zamanlı Dokunma & Gesture:** `scrcpy` kontrol protokolü ile anlık sürükleme, bildirim çubuğu çekme, kenardan geri gesture, uzun basma ve fare tekerleği (scroll wheel) ile kaydırma.
- **Doğrudan PC Klavyesi + `Ctrl+V`:** Telefon ekranına tıklayıp doğrudan PC klavyesinden yazma, `Backspace`/`Enter`/`Esc`/yön tuşları ve pano yapıştırma.
- **Tek Tık USB → Wi-Fi Geçişi:** USB ile bağlı telefonu kablosuz ADB (`tcpip 5555`) moduna geçirme ve çoklu cihazlar arasında anlık geçiş.
- **Canlı Ses Dinleme:**
  - **USB Medya Sesi (`output`):** Android 11+ tüm cihazlarda ekstra kablo olmadan YouTube/uygulama sesi.
  - **GSM / VoLTE Çağrı Sesi (`voice-call`):** Rootlu (`uid=0`) test cihazlarında ekstra donanım olmadan doğrudan USB üzerinden canlı arama sesi.
  - **PC Ses Girişi:** 3.5mm / USB ses kartı / mikrofon veya Bluetooth girişinden tarayıcıya canlı WAV akışı.
- **Telekom Test Kısayolları:** Arama yap/kapat, `*#*#4636#*#*`, `*#06#`, Uçak Modu aç/kapat, ekran döndürme ve PNG ekran görüntüsü.

---

## Linux Sunucu Kurulumu (7/24 Test Odası)

```bash
git clone https://github.com/Odesyus/UzakBaglanti.git /opt/PhoneBridge
cd /opt/PhoneBridge
chmod +x install_linux.sh start_linux.sh
./install_linux.sh
```

Hemen başlatmak için:
```bash
./start_linux.sh
```

### 7/24 Arka Plan Servisi (`systemd`)
```bash
sudo cp phone-bridge.service /etc/systemd/system/phone-bridge.service
sudo systemctl daemon-reload
sudo systemctl enable --now phone-bridge
sudo systemctl status phone-bridge
```
> **Not:** Sunucuda güvenlik duvarı açıksa `5055` portuna izin verin (`sudo ufw allow 5055/tcp`). Ekip arkadaşlarınız tarayıcıdan `http://<LINUX_SUNUCU_IP>:5055` adresiyle bağlanabilir.

---

## Windows Kurulumu
1. **Python 3.10+** yüklü olmalıdır.
2. `Kurulum.bat` dosyasına çift tıklayın *(sanal ortamı kurar, Python paketlerini yükler ve `ADB` + `scrcpy-server` dosyalarını otomatik indirir)*.
3. `Baslat_PhoneBridge.bat` dosyasına çift tıklayın.
4. Tarayıcıdan `http://127.0.0.1:5055` adresini açın.
