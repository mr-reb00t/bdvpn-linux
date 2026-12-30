# bdvpn-linux

[English](README.md) · **Español**

Cliente no oficial para Linux de Bitdefender Premium VPN. Bitdefender no tiene cliente
para Linux. Este entra con **tu propia cuenta**, registra tu equipo como un dispositivo
más y se conecta por WireGuard.

> **Sin relación con Bitdefender, que no lo respalda ni le da soporte.** "Bitdefender" es
> una marca de su propietario y aquí sólo indica con qué funciona.
> [Léelo antes de usarlo](#antes-de-usarlo).

## Qué necesitas

- Una cuenta de Bitdefender con suscripción **Premium VPN**, suelta o en un paquete. Sólo
  se ha probado con ella, no con el plan gratuito.
- **Una plaza de dispositivo libre.** Tu Linux cuenta como un equipo más. Si están todas
  ocupadas, borra uno en [central.bitdefender.com/devices](https://central.bitdefender.com/devices).
- Linux con Python 3.8+ y `wireguard-tools`. El instalador los añade.
- Chromium, Chrome, Brave, Edge o Firefox para el login. Puede estar
  [en otro ordenador](#servidor-sin-pantalla).

## Instalación

```bash
curl -fsSL https://github.com/mr-reb00t/bdvpn-linux/releases/latest/download/install.sh | sh
```

Instala los paquetes que falten, `/usr/local/bin/bdvpn` y un temporizador diario de
systemd. Para eso usa `sudo`. Si prefieres leerlo antes:

```bash
curl -fsSLO https://github.com/mr-reb00t/bdvpn-linux/releases/latest/download/install.sh
less install.sh
sh install.sh
```

El cliente es un único fichero de Python sin dependencias de pip: también puedes
descargar `bdvpn.py` de las [versiones publicadas](https://github.com/mr-reb00t/bdvpn-linux/releases)
y ejecutarlo tal cual. Para actualizar: `bdvpn update`.

## Uso

```bash
bdvpn login               # una vez
bdvpn list --country ES   # ubicaciones
bdvpn connect madrid      # también: ES, mad, el nombre de un servidor, o fastest
bdvpn status
bdvpn down
```

`connect` elige el servidor menos cargado y siempre pide una configuración nueva. Para
cambiar de ubicación, ejecútalo otra vez. Las ciudades van en inglés. `fastest` elige la
ciudad con menor latencia desde donde estás; si ya estás conectado, usa la última medición.

| Orden | Qué hace |
|---|---|
| `login [--name NOMBRE]` | login y alta de este equipo |
| `list [--country ES] [--search texto]` | ubicaciones y carga |
| `connect <ubicación> [--kill-switch]` | configuración nueva y túnel arriba |
| `down` | baja el túnel y el kill switch |
| `status` | túnel, kill switch e IP pública |
| `run <ubicación> -- <programa>` | sólo ese programa por la VPN |
| `autoconnect on <ubicación> [--kill-switch]`, `off` | conecta al arrancar y reconecta |
| `get <ubicación> [-o fichero]` | escribe el `.conf` de WireGuard sin conectar |
| `account` | suscripción y plazas |
| `logout` | cierra la sesión de este equipo |
| `keepalive` | marca la sesión como en uso; el temporizador lo lanza a diario |
| `install`, `update`, `uninstall` | comando y servicios |

### Un solo programa por la VPN

```bash
bdvpn run madrid -- curl https://ipinfo.io/json
bdvpn run madrid -- firefox
```

El resto del equipo mantiene su conexión normal, así que es la opción segura en un
servidor remoto. El programa no tiene otra salida: si la VPN cae, se queda sin red. Usa el
DNS de la VPN y no ve tu red local.

- **Cierra antes el navegador.** Si ya está abierto, la ventana nueva pertenece al proceso
  antiguo, que está **fuera** de la VPN.
- Puedes lanzar varios programas a la vez en la misma ubicación, pero no junto a `connect`.
- No se ha probado con programas Snap ni Flatpak.

### Conectar al arrancar

```bash
bdvpn autoconnect on madrid --kill-switch
bdvpn autoconnect off
```

Necesita systemd. Conecta al arrancar y, si el túnel falla, reconecta y prueba otros
servidores de la misma ubicación. Un servidor que deja de responder tarda unos 4 minutos
en detectarse. Con `--kill-switch`, el tráfico queda bloqueado desde el arranque hasta que
conecta.

`connect` y `down` lo paran hasta el siguiente arranque. `off` deja como estén el túnel y
el kill switch actuales; `bdvpn down` los quita.

### Kill switch

```bash
bdvpn connect madrid --kill-switch    # o -k
```

Si el túnel se cae, nada sale con tu IP real. Se mantiene al cambiar de ubicación y sólo
se quita con `bdvpn down`. Necesita `nftables`, que el instalador añade. También cubre el
tráfico reenviado, como el de los contenedores de Docker.

Lo que sigue permitido fuera del túnel:

- **Tu red local.** Si no se usa el DNS de la VPN (ver [DNS](#conviene-saber)) y tu
  servidor DNS está en la red local, los nombres se siguen resolviendo ahí aunque caiga el
  túnel.
- **Las direcciones de la API de Bitdefender**, sólo por el puerto 443, para poder
  reconectar.

Por sí solo no sobrevive a un reinicio; eso lo resuelve
[`autoconnect`](#conectar-al-arrancar). Recargar el servicio `nftables` puede quitarlo:
repite `connect`.

## Cómo funciona el login

1. `bdvpn login` abre **la página de login de Bitdefender** en una ventana temporal del
   navegador. La contraseña y el 2FA se escriben ahí. Este programa no los ve.
2. La página devuelve un código de un solo uso, y el cliente lo cambia por una sesión.
3. El cliente registra tu equipo con su nombre, modelo, arquitectura y dirección MAC, como
   hacen las apps oficiales. El servidor le asigna un **device ID** y ocupa una plaza.
4. A partir de ahí genera configuraciones WireGuard sin volver a preguntarte.

El login se hace una vez. Si la sesión caduca, el cliente te lo dice: repite
`bdvpn login`. Conserva el device ID, así que no gasta otra plaza. No se sabe cuánto dura
una sesión.

### Device ID y plazas

- Cada equipo tiene su propio device ID. Haz `login` en cada uno; no copies la sesión de
  uno a otro.
- Un túnel por equipo registrado: una configuración nueva, con `connect` o con `get`,
  sustituye a la anterior.
- `logout` cierra la sesión pero **no libera la plaza**. Para liberarla, borra el equipo en
  Central.
- `no free device slots` significa que antes tienes que borrar allí algún equipo.

### Servidor sin pantalla

En un ordenador con navegador (Linux o Windows):

```bash
python3 bdvpn.py login --print-code
```

En el servidor, pega el código cuando lo pida:

```bash
bdvpn login --code -
```

El código sirve una vez y da acceso a tu cuenta. Trátalo como una contraseña.

## Conviene saber

- **`connect` manda por la VPN todo el tráfico de la máquina.** En un servidor remoto puede
  dejarte sin acceso: usa ahí `run`. La red local sigue accesible.
- **El kill switch es opcional.** Sin él, si el túnel desaparece el tráfico sale con
  normalidad.
- **IPv6** queda bloqueado mientras estás conectado, porque la VPN sólo lleva IPv4.
- **DNS:** se usa el de la VPN si existe `resolvconf` (paquete `openresolv` en Debian). Si
  no, se mantiene el del sistema y el cliente lo avisa.
- **Docker:** `connect` necesita un contenedor privilegiado.
- **Tu sesión** está en `~/.config/bdvpn/` y sólo la puedes leer tú. Da acceso a tu cuenta
  de Bitdefender, no sólo a la VPN.
- `status` consulta tu IP pública en `ipinfo.io`.

Probado en Debian 12, Ubuntu 24.04 y Kali. En Fedora y Arch sólo se han probado la
instalación y las consultas, no el túnel.

Antes de abrir un issue lee [SECURITY.md](SECURITY.md): algunos ficheros y salidas de este
programa dan acceso a tu cuenta.

## Antes de usarlo

- Depende de servicios que Bitdefender no documenta. Puede cambiarlos o bloquearlo cuando
  quiera.
- [Las condiciones de Bitdefender](https://www.bitdefender.com/en-us/site/view/subscription-agreement-and-terms-of-services-for-home-user-solutions)
  limitan el servicio a uso personal y no comercial, y restringen la ingeniería inversa y
  la integración en otro software salvo lo que permita la ley. **Usar un cliente no
  oficial puede incumplirlas y costarte la suspensión de la cuenta.** Tú decides.
- No evita el pago, el límite de dispositivos ni los controles de acceso, y no se
  aceptarán cambios para hacerlo.
- No pidas soporte a Bitdefender por este cliente.

Si representas a Bitdefender y tienes alguna objeción, abre un issue.

## Desinstalar

```bash
bdvpn down
bdvpn logout
bdvpn uninstall
rm -r ~/.config/bdvpn
sudo rm -f /etc/wireguard/bdvpn.conf
```

Después borra el equipo en Central para liberar la plaza.

## Licencia

[MIT](LICENSE). Cubre sólo este código, no los servicios ni las marcas de Bitdefender.
