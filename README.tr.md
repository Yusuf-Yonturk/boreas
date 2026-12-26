![Boreas: Linux için ASUS ROG ve TUF kontrol uygulaması](docs/banner.png)

**Linux için ASUS uygulaması:** ASUS dizüstünüzü Linux'ta tek küçük pencereden yönetin.

[English](README.md) · **Türkçe** · [Web sitesi](https://yusufyonturk.com/boreas/)

<p align="center">
  <img src="docs/demo.gif" alt="Boreas ana penceresi farklı temalarda; Fanlar ve güç sayfası sekmeleri geziyor: Güç, İşlemci ve Ekran kartı.">
</p>

## Nedir

Boreas, Linux'ta ASUS dizüstüler için bir Armoury Crate alternatifidir.
Özgür ve açık kaynaktır.
Çekirdeğin asus-wmi ve asus-armoury sürücüleriyle çalışır. [asus-linux.org](https://asus-linux.org) geliştiricileri asus-wmi'yi genişletti ve asus-armoury'yi yazdı.
Boreas bir sistem servisi (`boreasd`) ve bir tepsi uygulamasından (`boreas`) oluşur. asusd, supergfxd ve rog-control-center'ın yerini alır.
AMD Ryzen'de kendi küçük çekirdek modülünü de ekler.
Windows'ta [G-Helper](https://github.com/seerge/g-helper) kullandıysanız pencere size tanıdık gelecek.

## Kurulum

Gerekenler:

- systemd kullanan bir dağıtım
- asus-wmi ve asus-armoury sürücüleri olan bir çekirdek
- Python 3.11 ya da daha yenisi, PySide6 ve Qt SVG ile
- kullanıcınızın `wheel` grubunda olması

```bash
git clone https://github.com/Yusuf-Yonturk/boreas.git
cd boreas
sudo ./install.sh
```

Sonra uygulama menüsünden **Boreas**'ı açın.

Kurulum asusd, supergfxd ve power-profiles-daemon'ı maskeler. Boreas ve asusctl aynı anda çalışamaz. Bkz. [kurulumun neyi değiştirdiği](docs/install.md#what-the-installer-changes).

Fedora Atomic gibi salt okunur bir sistemde kurulum Boreas'ı `/usr/local` altına koyar.
`sudo ./install.sh --prefix DIR` ile başka bir yer seçebilirsiniz. Oraya yalnız root yazabilmelidir. Güncellemeler seçtiğiniz yerde kalır.

Boreas'ı kaldırmak için `sudo ./uninstall.sh` çalıştırın. Ayarlarınız `/etc/boreas` içinde kalır.

Tüm gereksinimler, diller ve yazı tipleri [docs/install.md](docs/install.md) dosyasında.

### Arch, CachyOS ve pacman kullanan diğer dağıtımlar

```bash
curl -O https://yusuf-yonturk.github.io/boreas-repo/boreas.asc
sudo pacman-key --add boreas.asc
sudo pacman-key --lsign-key 56E3711BFF6CA4A3C98354812B6971F1FB47207B
printf '\n[boreas]\nServer = https://yusuf-yonturk.github.io/boreas-repo/$arch\n' | sudo tee -a /etc/pacman.conf
sudo pacman -Sy boreas
```

Sonra uygulama menüsünden **Boreas**'ı açın ve **Boreas'ı etkinleştir**'i seçin.

Ayrıntılar [docs/install.md](docs/install.md#arch-and-cachyos-package) dosyasında.

### NixOS

Depo, NixOS modülü olan bir flake: onu sistem flake'inize ekleyip `services.boreas.enable = true;` yazın. Ayrıntılar [docs/nixos.md](docs/nixos.md) dosyasında.

## Özellikler

- Sessiz, Dengeli ve Turbo modları. Kendi modlarınızı da ekleyebilirsiniz.
- Her mod kendi fan eğrilerini, güç limitlerini, CPU Boost'u, güç profilini ve sıcaklık hedefini saklar. Pil için güç limitleri ayrı ayarlanabilir.
- CPU, GPU ve orta fan için özel fan eğrileri.
- CPU güç limitleri, NVIDIA Dynamic Boost ve GPU sıcaklık hedefi.
- Desteklenen dizüstülerde her mod için 75-95 °C arası CPU sıcaklık hedefi. Desteklenen AMD Ryzen'de bunu CPU kendisi tutar (SMU).
- Pilde ya da prizde modun kendiliğinden değişmesi.
- ROG tuşu ve Aura tuşu (Fn+F4, varsayılan kapalı) için eylemler: Boreas'ı açma, sonraki mod, mikrofonu ya da hoparlörü kapatma, kamera, dokunmatik yüzey, overdrive, yenileme hızı, klavye parlaklığı, sonraki efekt. Çekirdek değiştirmiyorsa fan tuşuyla mod değiştirme.
- Kamera, dokunmatik yüzey, açılış sesi, uyku türü ve kapak kapalıyken çalışmaya devam etme anahtarları.
- GPU modları: Eco, Standart, Optimized ve Ultimate. cardwire ile Smart.
- Aura klavye efektleri ve parlaklığı. Aura'sı olmayan TUF modellerinde tek renk klavye ışığı.
- Her tuşa ayrı sabit renk; şimdilik Strix 17 (G713 / G733P) klavye düzeninde.
- Klavye profilleri: kaydedip aralarında geçtiğiniz ışık ayarları.
- Oyunlar: bir oyuna ya da bütün oyunlara (Steam, Heroic, Lutris, Proton) bir mod ve bir klavye profili. Oyun kapanınca önceki mod geri gelir.
- CPU sıcaklığını, GPU modunu ya da pili izleyen klavye rengi.
- Ekran kartı: dGPU uyanıkken canlı saat hızları, güç, sıcaklık ve VRAM; her mod için saat ofsetleri ve güç limiti (varsayılan kapalı); dGPU'yu uyanık tutan uygulamalar ve onları kapatıp hemen geçiş yapan bir pencere.
- Pil şarj limiti, bir kerelik tam şarj ve pilin sağlığı, döngü sayısı, watt-saati ve kalan süresi.
- Son 5 dakikanın grafiklerini gösteren canlı izleme, sistem bilgisi penceresi ve hata bildirimi için ayıklanmış tanılama metni.
- Yenileme hızı ve panel overdrive. Yenileme hızı KDE, GNOME 48+, Hyprland, sway ve öbür wlroots masaüstlerinde ve X11'de çalışır.
- Sesle yazdırma: bir kısayolu basılı tutup konuşun, metin yazdığınız yere yazılsın. Tanıma whisper.cpp ile bilgisayarınızda yapılır. Siz açana kadar kapalıdır.
- Ekran klavyesi (ABD ve Türkçe tuş etiketleri) ve pencerede oyun koluyla gezinme; ikisi de Ayarlar'ın Ses ve masaüstü sekmesinde. Klavye için `/dev/uinput` yazma izni gerekir; Boreas bu izni değiştirmez.
- PipeWire üzerinden gürültü engelleme, ekolayzır, yankı, yankılanma ve ses perdesi sunan sanal mikrofon. Siz açana kadar kapalıdır.
- 11 temel dil ve makineyle çevrilmiş 27 dil daha, Açık ve Koyu'ya ek 60 tema, uygulama içinden güncelleme.

Tam tablo ve henüz olmayanların listesi [docs/features.md](docs/features.md) dosyasında.

Rehberler: [Linux'ta Armoury Crate: neler çalışır, neler çalışmaz](https://yusufyonturk.com/boreas/rehber/armoury-crate-linux/) · [ASUS dizüstünde fan eğrisi](https://yusufyonturk.com/boreas/rehber/asus-fan-egrisi-linux/)

## Temalar

![Boreas penceresi 60 temasıyla, yan yana](docs/themes-wall.tr.jpg)

Boreas'ta Açık ve Koyu'ya ek 60 tema var: koyu, açık ve renkli temalar.
Bunların 26'sı pencerenin arkasına bir manzara çizer; örneğin bir çam ormanı, bir buzul ya da synthwave gün batımı.
Başlıktaki tema düğmesine tıklayıp **Daha fazla tema…** seçeneğinden birini seçin. Boreas seçiminizi saklar.

## Denenen donanım

| Model | Dağıtım, çekirdek | Durum |
|---|---|---|
| ROG Strix G713PV | CachyOS, çekirdek 7.3 (asus-armoury) | burada geliştirildi ve denendi |
| TUF Gaming A15 FA506QM | Fedora 45, çekirdek 7.3 (asus-nb-wmi) | bir kullanıcı denedi ([#10](https://github.com/Yusuf-Yonturk/boreas/issues/10)): modlar, klavye rengi, yeniden başlatmadan sonra Eco, CPU sıcaklık tavanı (SMU). Bu modelde güç limitleri, özel fan eğrileri ve MUX yok |

Boreas tek bir model için yazılmış kod değil, çekirdeğin standart arayüzlerini kullanır. Dizüstünüzde olmayan ayarları gizler.

Başka bir modeliniz mi var? Boreas'ı çalıştırın ve bir [donanım raporu](https://github.com/Yusuf-Yonturk/boreas/issues/new?template=hardware_report.yml) gönderin. Her şey çalışsa da çalışmasa da gönderin.

## Kullanım

```bash
boreas                   # tepsi uygulamasını açar
boreasctl status
boreasctl mode turbo     # silent, balanced, turbo, next, prev ya da özel bir modun kimliği
boreasctl rog-key next   # ROG tuşu sonraki moda geçsin
boreasctl gpu eco        # eco, standard, optimized, ultimate ya da smart (yalnız cardwire)
boreasctl charge 80      # yüzde olarak şarj limiti
boreasctl kbd 2          # klavye parlaklığı, 0-3
boreasctl aura-key esc '#ff0000' w '#ffffff'
boreasctl cputemp 85     # etkin modun hedefi, "default" kapatır
boreasctl cpufloor 45    # hedef SPL'yi hiçbir zaman 45 W altına çekmez
```

Fan eğrileri, güç limitleri, CPU Boost, güç profili ve klavye efektleri pencereden ayarlanır.

Pencere sistemin temasını izler. Başlıktaki tema düğmesi Otomatik, Açık ve Koyu arasında geçer; **Daha fazla tema…** kalanları açar.

Pencereyi başka ayarlarla da açabilirsiniz:

```bash
BOREAS_THEME=dark boreas   # koyu tema; bir temanın kimliği de olur, örneğin tokyo-night
BOREAS_SCALE=1 boreas      # pencere boyutu, varsayılan 0.78
BOREAS_LANG=ja boreas      # dil
```

`BOREAS_THEME` yalnız tema düğmesi Otomatik'teyken çalışır.

Sağ üstteki **Fanlar ve güç** düğmesi Fanlar, Güç, İşlemci ve Ekran kartı sekmelerinin olduğu sayfayı açar. Geri dönmek için yine basın. Diğer ayarlar **Ayarlar** penceresindedir.

## GPU modları

- Varsayılan arka uç **Firmware**'dir.
- **Ultimate** MUX'u değiştirir. Yeniden başlatma gerekir.
- Firmware'de **Eco** ve **Optimized** için NVIDIA dGPU gerekir.
- Bir uygulama dGPU'yu kullanırken Eco bekler. KDE Plasma'da Wayland altında Eco bir sonraki açılışta başlar.
- İsteğe bağlı **cardwire** arka ucu yeniden başlatmadan Eco sağlar ve Smart'ı ekler. cardwire'ı kendiniz kurun. Bazzite'ta zaten var.
- cardwire'da Optimized modu yoktur.
- cardwire yalnız Wayland'de çalışır.
- cardwire arka ucu yalnız cardwire 0.12.3 ile tek bir ROG Strix G713PV'de denendi. cardwire 0.13 ve Radeon dGPU'lar denenmedi.
- Eski `ebpf` ayarları cardwire'a geçer. cardwire yoksa firmware'e geçer.

Ayrıntılar [docs/gpu-engine.md](docs/gpu-engine.md) dosyasında. cardwire kurulumu için [cardwire arka ucu](docs/gpu-engine.md#cardwire-backend-d-bus) bölümüne bakın.

## CPU sıcaklık hedefi

Her moda 75 ile 95 °C arasında bir hedef verilebilir.
Boreas bu hedefi yazılımla, CPU güç limitlerini düşürerek tutar. CPU yine de kısa süre hedefin üstüne çıkabilir.
Bu yazılımsal hedef yalnız dizüstünün aralığı bildirilen ASUS CPU güç kontrolleri varsa sunulur.
Aynı anda başka bir güç ayarlama servisi çalıştırmayın.

Desteklenen AMD Ryzen dizüstülerinde tavanı CPU'nun kendi denetleyicisi (SMU) tutabilir. Bunun için Boreas'ın kendi `boreas_smu` çekirdek modülü kullanılır.
Modül varsayılan olarak açıktır ve henüz yenidir. `dkms` ve çekirdeğinizin başlık dosyaları gerekir.
Salt okunur bir sistemde kurulum modülü derlemez. `packaging/fedora/` içinde modül için bir akmods tarifi var.
BIOS'ta `\_SB.AM00` kilidi gerekir; Ryzen 4000 ve 5000 mobil işlemciler bunun dışındadır. Aşağıdaki kontrol bunu gösterir.
Modül yoksa ya da hata verirse Boreas yazılımsal hedefi kullanır.
Oyunda, sessiz bir modda düşük bir tavan işlemci hızını epey düşürebilir. Bkz. [docs/cpu-smu.md](docs/cpu-smu.md).
Modülü kapatmak için `sudo BOREAS_SMU=0 ./install.sh` çalıştırın. Bu seçim güncellemelerden sonra da kalır.

Dizüstünüzü hiçbir şey kurmadan 10 saniyede kontrol etmek için:

```bash
curl -LO https://raw.githubusercontent.com/Yusuf-Yonturk/boreas/main/tools/smu-check.sh
sudo sh smu-check.sh
```

Daha fazlası [docs/cpu-temperature.md](docs/cpu-temperature.md) ve [docs/cpu-smu.md](docs/cpu-smu.md) dosyalarında.

## Güncelleme

Boreas günde bir kez GitHub'a bakar. Yeni bir sürüm çıktıysa pencerede **Güncelle** görünür.
**Güncelle** pkexec ile şifrenizi sorar, sürümü kurar ve uygulamayı yeniden başlatır.
Elle güncellemek için depoda `git pull` ve `sudo ./install.sh` çalıştırın. Sonra `boreas`'tan çıkıp yeniden açın.
Kontrolü kapatmak için tepsi menüsündeki **Güncellemeleri denetle** seçeneğini kullanın ya da `BOREAS_NO_UPDATE_CHECK=1` ayarlayın.

Paketle kurulumda uygulama içi güncelleme yoktur. Paket sistemin geri kalanıyla birlikte güncellenir: `sudo pacman -Syu`.

Tüm adımlar [docs/install.md](docs/install.md#updating) dosyasında.

## Katkıda bulunma

Hata bildirimleri, çeviriler ve pull request'ler memnuniyetle karşılanır. En çok başka ASUS dizüstülerinden gelen raporlar işe yarar.
Çalışma adımları, testler ve yeni dil ekleme için [CONTRIBUTING.tr.md](CONTRIBUTING.tr.md) dosyasına bakın.

### Kaynaktan çalıştırma

Python 3.11 ya da daha yenisi ve PySide6 gerekir. Pencereyi kaynaktan açmak için Boreas kurulu ve etkin olmalıdır.

```bash
git clone https://github.com/Yusuf-Yonturk/boreas.git
cd boreas
python3 -m unittest discover -s tests   # testler sahte donanım dosyaları kullanır, laptopunuza dokunmaz
python3 -m boreas.gui.app               # pencerenin sizdeki halini açar; önce açık olanda Çıkış'a basın
```

Her adımın açıklaması ve servisteki bir değişikliğin nasıl deneneceği [CONTRIBUTING.tr.md](CONTRIBUTING.tr.md#kaynaktan-çalıştırma) dosyasındadır.

## Teşekkürler

- GPU geçiş servisi için luytan ve katkıda bulunanların geliştirdiği [cardwire](https://github.com/OpenGamingCollective/cardwire) projesine. Bkz. [üçüncü taraf bildirimleri](THIRD_PARTY_NOTICES.md).
- ASUS donanımı üzerine açık kaynak çalışmaları için Serge'ye ve [G-Helper](https://github.com/seerge/g-helper) topluluğuna.
- asus-wmi sürücüsü, asus-armoury sürücüsü ve asusctl üzerindeki çalışmaları için [asus-linux.org](https://asus-linux.org) topluluğuna.
- [RyzenAdj](https://github.com/FlyGoat/RyzenAdj), [PawnIO.Modules](https://github.com/namazso/PawnIO.Modules) ve [ryzen_smu](https://github.com/amkillam/ryzen_smu) projelerine. Boreas kendi SMU modülünü yazdı ve onların açık çalışmalarıyla karşılaştırarak doğruladı.
- Herkese açık ACPI tabloları için [Linux Hardware Project](https://github.com/linuxhw/ACPI)'e.

## Lisans

Copyright (C) 2026 Yusuf Yontürk. [GPL-3.0](LICENSE) lisansıyla dağıtılır. `smu/` içindeki çekirdek modülü
GPL-2.0-only lisanslıdır. Donanım kaynakları için [üçüncü taraf bildirimlerine](THIRD_PARTY_NOTICES.md) bakın.

ASUS, ROG, TUF ve Armoury Crate, ASUSTeK Computer Inc.'in ticari markalarıdır. Bu proje ASUS ile bağlantılı değildir.
