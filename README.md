# Rhizo

Rhizo runs Android on Linux without a virtual machine. It boots a stock [GSI](https://source.android.com/docs/setup/build/gsi) on the host kernel, using [SELinux namespaces](https://github.com/stephensmalley/selinux-kernel/tree/working-selinuxns) to enforce the Android policy separately from the host policy.

Rhizo consists of a vendor image with [HALs](src/android/hal/) for the host's devices and services, an extended [SELinux namespace](kernel/patches/selinux/) patch series, and kernel patches that confine [binder](kernel/patches/binder/), [eBPF networking](kernel/patches/bpf/), and [Wi-Fi](kernel/patches/wifi/) to the Android namespaces. The original SELinux namespace series is by Stephen Smalley and others.

Android uses the host's display, GPU, audio, camera, sensors, Wi-Fi, and Bluetooth.

The GSI image and platform SELinux policy are not changed. At boot, Rhizo replaces a few init and property files with edited copies.

### ...vs a container approach

Container approaches typically use an Android image modified for the container, which has to be ported to each new release. Rhizo starts from a stock GSI and keeps most changes in the vendor image and kernel.

### ...vs a VM approach

A virtual machine runs a second kernel and typically virtualizes graphics, audio, and input. Rhizo shares the host kernel, and the HALs use the host's devices and services.

## Architecture

![Rhizo architecture](.github/architecture.svg)

## Supported

- x86_64
- Android 16, Android 17
- Android 15, for app testing only, on Google's GSI
- CachyOS + KDE Plasma
- Ubuntu 24.04 + GNOME

## Install

Download the packages from [Releases](https://github.com/liambilsbury/rhizo/releases), then:

CachyOS:

```bash
sudo pacman -U ./rhizo-[0-9]*.pkg.tar.zst ./linux-rhizo-*.pkg.tar.zst
```

Ubuntu 24.04:

```bash
sudo apt install ./rhizo_*.deb ./linux-image-*rhizo*.deb ./linux-headers-*rhizo*.deb
```

Reboot into the Rhizo kernel, then:

```bash
rhizo start
```

Android 16 is the default. Android 17 is recommended for the newer security patches (2026-06-05, compared with 2025-12-05). To switch to Android 17:

```bash
rhizo stop
sudo rhizo gsi update --release a17
rhizo start
```

Android 15 is not officially supported, as it uses Google's GSI (which is licensed by Google for app testing only).

```bash
printf 'a15\t%s\t%s\t%s\n' \
  https://dl.google.com/developers/android/vic/images/gsi/aosp_x86_64-exp-BP1A.250405.005.C1-13151952-12978bf9.zip \
  12978bf94c1e8dfee598941641df2aa73d29a0f967cc00f4f36b87ac1ed77bf2 \
  "Android 15 BP1A.250405.005.C1, Google's GSI" | sudo tee -a /etc/rhizo/gsi-pins.tsv
sudo rhizo prepare --release a15 --wipe-data
```

## Build

```bash
make setup
make inputs ACCEPT_ANDROID_SDK_LICENSE=1
make arch                       # -> var/arch-pkg/
make kernel-inputs kernel-arch  # -> var/kernel/cachyos/
make deb                        # -> var/debs/
make kernel-inputs kernel-deb   # -> var/kernel/ubuntu/
```

### GSI

The install downloads the prebuilt `gsi_x86_64` GSI from [Releases](https://github.com/liambilsbury/rhizo/releases). You can also build it yourself:

```bash
make gsi                        # Android 16 -> var/gsi-build/
make inputs-a17                 # the Android 17 AOSP checkout
make gsi RELEASE=a17            # Android 17 -> var/gsi-build/
```

## License

[BSL 1.1](LICENSE)
