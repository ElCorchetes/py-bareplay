"""Background USB polling, pairing detection and CarPlay mode switching.

Runs entirely off the Qt GUI thread so plugging/unplugging an iPhone never
freezes the window.
"""

import time

from PyQt6.QtCore import QThread, pyqtSignal

from carplay.transport.linux_usb import LinuxUsbTransport, UsbmuxClient
from carplay.i18n import t


class UsbMonitorWorker(QThread):
    """Background worker thread for USB polling, pairing detection, and mode switching."""

    status_text = pyqtSignal(str)
    carkit_needed = pyqtSignal(str, str)  # iface, ip
    disconnected = pyqtSignal()
    ip_discovered = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.running = True
        self.carkit_active = False
        self.carkit_connecting = False

    def stop(self):
        self.running = False
        self.wait(1500)

    def run(self):
        missing_count = 0
        usb_no_iface_count = 0
        usb_triggered = False

        while self.running:
            try:
                devs = LinuxUsbTransport.list_apple_devices()
                iface_early = LinuxUsbTransport.find_iphone_network_interface()
                # En config CarPlay el usbmuxd clasico se queda ciego (solo habla
                # USBMUX v2 por bulk) y pyusb puede no reclamar: la presencia
                # fisica es devs OR interfaz NCM. No tratar como desconectado
                # si hay NCM aunque pyusb/usbmux aun no lo vean.
                if not devs and not iface_early:
                    missing_count += 1
                    if missing_count >= 2:
                        if usb_triggered:
                            print("[USB-Worker] iPhone desconectado. Esperando reconexión...")
                            self.status_text.emit(t("status.iphone_disconnected"))
                        usb_triggered = False
                        self.carkit_active = False
                        self.carkit_connecting = False
                        self.disconnected.emit()
                    time.sleep(2.0)
                    continue

                missing_count = 0
                if not usb_triggered:
                    if iface_early:
                        # Si la interfaz NCM CarPlay ya existe (el iPhone ya estaba en config #6),
                        # no tocar usbmuxd para no activar el socket systemd en segundo plano.
                        usb_triggered = True
                    else:
                        mux = UsbmuxClient()
                        mux_devs = mux.list_devices()
                        if not mux_devs:
                            self.status_text.emit(t("status.unlock_iphone"))
                            time.sleep(2.0)
                            continue

                        print("[USB-Worker] Dispositivo emparejado detectado. Enviando Vendor Request 0x52...")
                        usb_no_iface_count = 0
                        try:
                            usb_triggered = LinuxUsbTransport.trigger_carplay_mode()
                        except Exception as e:
                            print(f"[USB-Worker] Error en trigger CarPlay: {e}")
                            usb_triggered = False

                iface = LinuxUsbTransport.find_iphone_network_interface()
                if iface:
                    usb_no_iface_count = 0
                    ip = LinuxUsbTransport.get_interface_ipv4(iface)
                    if ip:
                        self.ip_discovered.emit(ip)

                    if not self.carkit_active and not self.carkit_connecting:
                        self.status_text.emit(t("status.usb_network_active", iface=iface))
                        self.carkit_needed.emit(iface, ip or "172.20.10.2")
                else:
                    usb_no_iface_count += 1
                    if usb_no_iface_count >= 4:
                        print("[USB-Worker] Sin interfaz NCM tras varios ciclos — reenviando Vendor Request 0x52...")
                        usb_no_iface_count = 0
                        usb_triggered = False
                    self.status_text.emit(t("status.waiting_cdc_ncm"))

            except Exception as e:
                print(f"[USB-Worker] Error en ciclo de monitorización: {e}")

            time.sleep(2.0)
