# sessions/

Ficha manual de cada sesión de medición en un dispositivo: `SES-<dispositivo>-<AAAA-MM-DD>.json`. Se crea copiando `SES-D8-01-AAAA-MM-DD.template.json` y se llena a mano **antes** de la primera corrida.

- `smk_slm.py` y `fts_probe.py` se niegan a correr sin la ficha. Copian su contenido y su SHA-256 en cada `config.json` (`session`) y avisan de los campos vacíos (`empty_fields`).
- Por defecto se busca la ficha con la fecha local de hoy. Si la sesión cruza la medianoche, usar la variable `TP1_SESSION=SES-D8-01-<fecha>`.
- `ambient_temp_end_c` se llena al terminar. El `config.json` de cada corrida conserva la versión (y el hash) vigente al empezar. La ficha final se versiona junto con los resultados.
- En la ficha solo va lo que **no** se puede leer por adb. Lo legible va a `environment.json` (`device_info.py`): brillo crudo y modo, modo avión, Wi-Fi, Bluetooth, datos móviles, ahorro de energía, batería adaptable, No molestar, ubicación, swap (RAM Plus), uptime, estado térmico y temperaturas del HAL, y temperatura de batería.
- Las claves propias de Samsung no se adivinan. `device_info.py <run_id> start --settings-dump` guarda `settings list` en `raw/`, que se revisa (por datos personales) antes del commit.

Valores recomendados para D8-01 (rutas de One UI 7/8; anotar la ruta real de One UI 9 en `path`):

| Campo | Valor recomendado | Ruta orientativa |
|---|---|---|
| performance_profile | Estándar | Ajustes > Mantenimiento del dispositivo > Perfil de rendimiento |
| battery_protection | Básica o desactivada | Ajustes > Batería > Protección de la batería |
| fast_charging | Anotar | Ajustes > Batería > Más ajustes de batería |
| motion_smoothness | Estándar (60 Hz) | Ajustes > Pantalla > Fluidez de movimiento |
| auto_optimization_restart | Desactivado | Ajustes > Mantenimiento del dispositivo > Optimización automática |
| ram_plus | Anotar; no cambiar entre corridas | Ajustes > Mantenimiento del dispositivo > Memoria > RAM Plus |
| modes_and_routines_active | Ninguno | Ajustes > Modos y rutinas |
| auto_sync | Desactivada | Ajustes > Cuentas y copia de seguridad > Administrar cuentas |
| play_store_auto_update | Desactivada | Play Store > perfil > Ajustes > Preferencias de red |
| software_update_auto_download | Desactivada | Ajustes > Actualización de software |
| brightness_slider_pct | Fijo, bajo (p. ej. 25 %), brillo adaptable desactivado | Ajustes > Pantalla > Brillo |
| screen_timeout | 10 minutos (con `svc power stayon usb` la pantalla no se apaga, pero el sistema atenúa el brillo antes del tiempo de espera; un valor largo retrasa ese atenuado) | Ajustes > Pantalla > Tiempo de espera de la pantalla (One UI 9: Settings > Display > Screen timeout) |

El brillo efectivo (incluido el atenuado) lo registra `device_info.py` en cada captura, en el bloque `display`.
