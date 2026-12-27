# Boreas'a katkıda bulunma

[English](CONTRIBUTING.md) · **Türkçe**

Yardımın için teşekkürler! Hata bildirimleri, yeni laptop modeli desteği, çeviriler ve kod katkıları
memnuniyetle karşılanır.

## Hata ya da yeni model bildirmek

Bir [issue](../../issues/new/choose) aç ve şunları ekle:

- laptop modeli (örn. `ROG Strix G713PV`), dağıtım ve çekirdek sürümü (`uname -r`)
- tanılama metni: Ayarlar --> Görünüm --> Sistem bilgisi --> Tanılama ya da `boreasctl diagnostics` (paylaşmadan önce oku)
- `boreasctl status` çıktısı
- servis kayıtları: `journalctl -u boreasd -b --no-pager | tail -n 100`
- cardwire sorunları için sürümü ve kayıtları: `journalctl -u cardwired -b --no-pager | tail -n 100`

Boreas fan eğrilerini, CPU ve GPU güç limitlerini, CPU sıcaklık limitini ve GPU modunu doğrudan
donanıma yazar. Modelin henüz denenmediyse riskli bir şeyi değiştirmeden önce bunu issue'da belirt.

## Çalışma adımları

1. Depoyu fork'la ve kendi kopyanı klonla.
2. `main`'den bir branch aç: `feature/kisa-ad`, `fix/kisa-ad` ya da `i18n/dil-kodu`.
3. Değişikliğini yap ve testleri çalıştır (aşağıda).
4. `main`'e bir pull request aç. Tek bir konuya odaklı olsun ve nasıl denediğini yaz (hangi laptop,
   hangi dağıtım). Her adım [Pull request açmak](#pull-request-açmak) bölümünde.

`main` korumalıdır: değişiklikler testler geçtikten sonra pull request ile birleştirilir.

## Kaynaktan çalıştırma

Boreas iki parçadan oluşur. **Pencere** (`boreas/gui/`) senin kullanıcınla çalışır. **Servis** (`boreas/daemon.py`) root
olarak çalışır ve donanıma yazan tek parçadır. Bir değişikliği nasıl deneyeceğin, hangi parçayı değiştirdiğine bağlıdır.

Python 3.11 ya da daha yenisi ve PySide6 gerekir.

### 1. Kodu indir

```bash
git clone https://github.com/KULLANICI-ADIN/boreas.git   # kendi fork'un
cd boreas
```

Aşağıdaki bütün komutları bu klasörde çalıştır.

### 2. Testleri çalıştır

```bash
python3 -m unittest discover -s tests
```

Testler sahte donanım dosyaları olan bir klasör kullanır, laptopuna hiç dokunmaz. Root ya da ASUS laptop gerekmez.
Ekran yoksa, örneğin SSH ile bağlandıysan, komutun başına `QT_QPA_PLATFORM=offscreen` ekle.

### 3. Penceredeki bir değişikliği dene

1. Henüz yapmadıysan Boreas'ı kur ve etkinleştir. Pencere, çalışan servise ihtiyaç duyar.
2. Açık Boreas penceresinde **Çıkış**'a bas. X ile kapatmak onu yalnızca tepsiye gizler; ikinci kez başlatınca yine o eski
   pencere gelir.
3. Pencereyi kendi klasöründen başlat:

   ```bash
   python3 -m boreas.gui.app
   ```

Değişiklikler kendiliğinden yansımaz. Her değişiklikten sonra Çıkış'a bas ve komutu yeniden çalıştır. Düğmeler ve
kaydırıcılar gerçektir: kurulu servise gider ve laptopunun ayarlarını değiştirir.

### 4. Servisteki bir değişikliği dene

Bunu ancak testler geçtikten sonra yap, çünkü servis donanımına yazar.

```bash
sudo ./install.sh                       # kurulu kopyanın yerine senin klasörünü kurar
journalctl -u boreasd -b --no-pager | tail -n 100   # servisin yazdığı kayıtlar
```

Boreas'ı paket olarak kurduysan önce paketi kaldır (Arch ve CachyOS'ta `sudo pacman -R boreas`). Paket dururken
`install.sh` bir mesaj yazıp durur. Geri dönmek için `sudo ./uninstall.sh` çalıştır ve paketi yeniden kur.

Servis yalnızca standart kütüphaneyi kullanır; lütfen böyle kalsın.

### GPU arka uçları

GPU arka uçları firmware (varsayılan), cardwire ve `dgpu_disable` olmayan dizüstüler için isteğe bağlı PCI arka ucudur. eBPF GPU geçişi, sistem D-Bus'ı üzerinden resmî
`cardwired` servisini kullanır. cardwire'ı ayrıca kur; kurulum ve donanım testlerinin sınırları için
[GPU arka uçlarına](docs/gpu-engine.md) bak.

## Pull request açmak

Bir pull request tek bir konu içindir. İki fikrin varsa iki branch ve iki pull request aç.

Fork'unun eski halinden değil, güncel `main`'den başla. Fork'unu silmene gerek yok:

```bash
git remote add upstream https://github.com/Yusuf-Yonturk/boreas.git   # yalnızca bir kez
git fetch upstream
git switch -c feature/kisa-ad --no-track upstream/main
```

Değişikliğini yap, commit'le ve ne göndereceğine bak:

```bash
git diff --stat upstream/main...HEAD
```

Listede yalnızca değişikliğine ait dosyalar olmalı. Editör ve araç klasörlerini, README'deki fork notlarını ve yalnızca
kendi kurulumun için yaptığın değişiklikleri dışarıda bırak. Sonra branch'i gönder:

```bash
git push -u origin feature/kisa-ad
```

GitHub artık pull request açmayı önerir ve metin kutusunda kısa bir şablon hazır gelir. Şöyle doldur:

- **Başlık:** değiştirdiğin parça, sonra ne yaptığı. Örnek: `camera: add a test button next to the camera switch`
- **What does this change?** Kullanıcının artık ne gördüğü ve bunun pencerede nerede olduğu. Görünen bir şeyse ekran
  görüntüsü ekle.
- **How was it tested?** Test komutu, laptop modelin, dağıtımın, çekirdek sürümün (`uname -r`) ve elle neyi denediğin.
  Deneyemediğin bir şey varsa onu da yaz.

Başlık İngilizce olsun, açıklamayı Türkçe de yazabilirsin. Kusursuz olması gerekmez: sen aç, kalanını incelemede
birlikte düzeltiriz.

## Kod kuralları

- Donanım erişimi `boreas/hw.py` ve diğer arka uç modüllerinden yapılır, asla arayüzden değil.
- Yeni davranış için test ekle. Testler sahte bir sysfs ağacı (`BOREAS_SYSFS_ROOT`) kullandığı için her
  yerde çalışır.
- Kullanıcının gördüğü metinler İngilizce yazılır ve `_()` ile sarılır (arayüz) ya da düz İngilizce ileti
  olarak kalır (servis hataları); aşağıdaki Çeviriler bölümüne bak.
- Kod yorumlarını ve açıklamaları (docstring) İngilizce yaz.
- Önce bir issue'da konuşmadan yeni çalışma zamanı bağımlılığı ekleme.

## Çeviriler

Çekirdek diller (`ORDER`) [`boreas/translations.py`](boreas/translations.py) içindedir. Her İngilizce
kaynak metin, `ORDER` sırasıyla çevirilerden oluşan bir listeye karşılık gelir.
Diğer her dil tek bir dosyadır: `boreas/locales/<kod>.py`, içinde `T = {İngilizce kaynak: çeviri}`.
`translations.py` içindeki `EXTRA` listesindeki kodlar birleştirilir.

- **Bir çeviriyi düzeltmek:** listedeki metni ya da dilin `boreas/locales/` içindeki dosyasını değiştir.
  Oradaki dosyalar "Machine-translated draft" satırıyla başlar: o dili ana dili olarak konuşanların
  düzeltmeleri çok değerli.
- **Yeni dil eklemek** (örnek: İtalyanca, `it`):
  1. `python3 tools/i18n.py export it it.json` her kaynak metni boş değerle, her metin için kısa bir bağlamla
     (`_context`: yer tutucular ve metni gösteren dosyalar) ve korunacak ad ve terimlerin sözlüğüyle
     (`_glossary`) yazar.
  2. Değerleri doldur. `_context` ve `_glossary` olduğu gibi kalsın.
  3. `python3 tools/i18n.py import it it.json` `boreas/locales/it.py` dosyasını yazar ve denetler.
  4. 0 hata çıkana kadar `python3 tools/i18n.py check it`. Tam anahtar kümesini, yer tutucuları, boş değerleri,
     baştaki ve sondaki boşlukları, alfabe karıştıran kelimeleri (Latin bir kelimede Kiril harf), uzun
     çizgileri ve Unicode okları denetler. Kaynağın 2,5 katından uzun çeviri yalnız uyarıdır.
  5. Kodu `boreas/translations.py` içindeki `EXTRA`'ya ekle. Kod yeniyse dilin kendi dilindeki adını
     [`boreas/i18n.py`](boreas/i18n.py) içindeki `NAMES`'e ekle; o dili başka bir kodla anan yerel ad
     `ALIASES`'a girer. Pencere menüleri, Ayarlar ve `install.sh` menüsü dili oradan alır.
  6. Dil bir yazı tipi paketi gerektiriyorsa `install.sh` içindeki `case "$lang"` bloğuna yazı tipi uyarısı ve
     [docs/install.md](docs/install.md#language-and-fonts) yazı tipi tablosuna bir satır ekle. Qt'nin kendi
     kataloğunun adı farklıysa `boreas/gui/app.py` içindeki `QT_CATALOGS`'a ekle.
- `{name}` gibi yer tutucuları olduğu gibi bırak.

Bir metin herhangi bir dilde eksikse, yer tutucu bozulmuşsa ya da `EXTRA`'daki bir dosya yukarıdaki
denetimlerden geçmiyorsa `tests/test_i18n.py` başarısız olur.

## Sürüm yayımlamak

1. `boreas/__init__.py` içindeki `__version__` değerini yükselt.
2. [CHANGELOG.md](CHANGELOG.md) dosyasına o sürüm için bir bölüm ekle ve `main`'e birleştir.
3. `v<sürüm>` etiketini gönder.
4. Hemen ardından sürümü kendi hesabınla taslak olarak oluştur:
   `gh release create v<sürüm> --verify-tag --draft --title "Boreas <sürüm>"`.
5. `packaging/aur/boreas/PKGBUILD` ve `packaging/aur/boreas-smu-dkms/PKGBUILD` içinde `pkgver`'i ve tar
   dosyasının `sha256sums` değerini (modül değiştiyse `boreas-smu-dkms>=` bağımlılığını da) güncelleyip
   `main`'e birleştir. Ardından `packaging/repo/publish.sh --repo-dir <boreas-repo> --key <anahtar>` çalıştır,
   pacman deposunu commit'leyip gönder; betik kendisi bir şey göndermez.

Sürüm işi çalıştığında hiç sürüm yoksa CI taslağı kendisi oluşturur.
CI notları CHANGELOG.md'den doldurur ve sürümü yayımlar.
Eski güncelleyiciler için uyumluluk eklerini korur.
Etiket `__version__` ile uyuşmazsa ya da CHANGELOG.md'de o sürümün bölümü yoksa iş başarısız olur.
Sürümler yayımlandıktan sonra değiştirilemez. Kurulu kopyalar güncelleme notunu bir gün içinde gösterir.

## Lisans

Katkıda bulunarak katkının projenin geri kalanı gibi [GPL-3.0](LICENSE) ile lisanslanmasını kabul
etmiş olursun.
