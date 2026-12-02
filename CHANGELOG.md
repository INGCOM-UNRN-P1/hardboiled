# Changelog

Todos los cambios notables de este proyecto se documentan en este archivo.
Formato basado en [Keep a Changelog](https://keepachangelog.com/es-ES/1.1.0/);
versiones según [SemVer](https://semver.org/lang/es/).


## [2027-A.0] - 2026-12-02

### Agregado

- **web**: servir panel local de perifericos por WebSocket (`076b8a1`)
- **peripherals**: modelar teclado matricial LCD y PWM RGB (`e637543`)
- **debugger**: los punteros de la pila dicen a qué apuntan (Ola 42) (`24295c5`)
- **remote**: conectar sensores de Cyberdeck al ADC del emulador (`15fdaed`)
- **peripherals**: implementar protocolo de perifericos externos y especificaciones (`6fa42e4`)
- **pruebas**: aserciones de firmware en C, controles con until en `test` y botones por teclado (Ola 21) (`154012a`)
- **adc**: ADC multicanal con potenciómetros (QoL #64) (`6c6fb43`)
- **rebote**: rebote de contactos configurable en las entradas (QoL #74) (`37acff7`)
- **gpio**: puerto GPIO bidireccional con pull-ups, IRQ por pin y cortocircuitos (QoL #69) (`0385eb5`)
- **cli**: ayuda y errores de argparse en español (N-ECO-14) (`d674db1`)

### Cambiado

- **examples**: renombrar el ejemplo de Cyberdeck a hardline (`95fe4a4`)
- **remote**: renombrar Cyberdeck a Hardline en la interfaz (`c41def5`)
- **cpu**: registrar una línea base del emulador (`8372d4e`)

### Corregido

- **cpu**: contar correctamente los bloques comprimidos (`31a3959`)
- **tui**: omitir eventos cuando comienza el cierre (`b5230f4`)
- **remote**: liberar la IRQ según sus conexiones activas (`82c5288`)
- **web**: conservar teclas durante reinicios y recargas (`9b7d1ac`)
- **debugger**: recuperar sesiones con breakpoints dañados (`dbeb683`)
- **build**: invalidar la caché con dependencias transitivas (`8166657`)
- **mensajes**: unificar términos con el apunte en los textos docentes (Ola 43) (`cf74f64`)
- **sdk**: gpio_irq_enable descarta los flancos viejos antes de habilitar la IRQ (QoL #69) (`22b3043`)

### Documentación

- **readme**: sincronizar referencia generada de comandos (`9f4f2da`)
- **readme**: enlazar el sitio publicado del manual (`66966ff`)
- **site**: generar el sitio del manual con MkDocs (`f07722e`)
- **roadmap**: registrar la verificación parcial de Hardline en Android 10 (`777269b`)
- renombrar Cyberdeck a Hardline en guías y especificaciones (`721409c`)
- unificar el manual y actualizar los contratos de periféricos (`0faea89`)
- **readme**: actualizar información de contacto (`4e0100f`)
- **readme**: bishop, rachel y hardboiled sobre un mismo programa (N-HARDBOILED-02) (`853d309`)
- **manual**: el manual describe la placa, el SDK y la CLI reales (N-HARDBOILED-05) (`9e5c456`)
- **readme**: limitaciones, códigos de salida y salida JSON (N-ECO-09) (`c700f86`)
- declarar la licencia GPL-2.0-only (N-HARDBOILED-03) (`592bddd`)
- **readme**: referencia generada de requisitos y comandos (N-ECO-09) (`56e291f`)

### Mantenimiento

- **pages**: publicar el manual en GitHub Pages (`7c5ec3f`)
- **deps**: agregar el grupo docs con mkdocs-material (`11b7a2a`)
- **packaging**: verificar el panel desde el wheel instalado (`6790f12`)
- **deps**: declarar websockets como dependencia directa (`e8497c1`)
- **workflows**: actualizar actions a versiones con Node.js 24 (`4081523`)
- **deps**: apuntar cast-tools-common a INGCOM-UNRN (`51ddc63`)
- **remote**: esperar el montaje de PairingScreen en runners lentos (`b4af000`)
- **locale**: partir una línea de más de 100 columnas (`4764b65`)
- **estilo**: sacar ruff de la matriz para que no tape los tests (`0df3972`)
- **ruff**: cumplir el largo de linea y el formato exigidos por el CI (`3cc9444`)
- **release**: verificar cada tag sin publicar en PyPI (`cc80740`)
- **cli**: aceptar las opciones de argparse con o sin comillas (`da3571f`)
- **cli**: anotar los tipos del test de contrato para mypy estricto (`44913e0`)

## [Sin publicar]

### Agregado

- Sitio del manual en GitHub Pages (MkDocs Material): `scripts/build_docs.py` arma las
  páginas desde `MANUAL.md` y `docs/`, y el workflow `pages.yml` lo verifica en los PR y lo
  publica desde `main`.

- Ola 39: `run --web` y `--web-port`, SPA local empaquetada de teclado 4x4, LCD
  HD44780 16x2 (DDRAM/CGRAM) y LED RGB con PWM. Modelos MMIO con snapshots,
  entradas por cola y sincronización WebSocket; apertura desde la TUI con Ctrl+W,
  control de Host/Origin, práctica en C y CI de navegador con firmware real.

- Ola 42: en la vista de la pila, cada puntero local dice a qué apunta: otra variable de
  la pila (`p → v[2]`), una global (`f → triangulo`), una función o `NULL`.
- Ola 40: puente `run --remote` para Hardline, PIN obligatorio, tokens efímeros,
  mDNS y QR compartidos con cast-tools-common. Muestras de tres ejes al ADC por
  cola del motor, pulsadores y pulso de IRQ externo; guía y práctica reproducible.

- `hardboiled_test.h`: aserciones para probar firmware desde C sobre los registros de E/S (`HB_ASSERT_REG_EQ`, bits y campos, pull-ups, IRQ habilitadas y pendientes, `HB_ASSERT_CYCLES_AT_MOST`, `HB_ESPERAR`), con el resultado por la UART y el código de salida. Ejemplo `pruebas.c` (Ola 21).
- Contador de ciclos determinista en el PIC (`HB_CYCLES_LO`/`HB_CYCLES_HI`, `hb_cycles()`): `rdcycle` en el emulador devuelve tiempo del equipo y cambia entre corridas.
- `hardboiled test`: `[[case.check]]` (LEDs, display, pines del GPIO y UART en un ciclo dado) y `until_cycle`/`until_ms` para firmware que no termina; `--press BOTÓN@MOMENTO` y `--hasta MOMENTO` sin TOML.
- TUI: los botones se aprietan con `Alt+0`–`Alt+7` (antes sólo con el mouse); reasignables como `button_N`.

### Corregido

- El modo rápido cuenta los inicios de instrucción reales en bloques RV32IC y
  RV32IMC. Los ciclos y el perfil ya no incluyen mitades de instrucciones.
- El panel web conserva las teclas sostenidas al reiniciar la placa, recargar el
  firmware o retroceder. Cerrar una pestaña libera sus contactos.
- Hardline libera la IRQ al retirarse la última conexión que la solicitó. La
  liberación se encola incluso cuando el motor está ocupado.
- La TUI abre sesiones con archivos de breakpoints dañados, avisa si descarta
  entradas y conserva las válidas. El guardado reemplaza el archivo de forma
  atómica.
- La caché de `run` y la recarga automática siguen los encabezados transitivos,
  los cambios de prioridad en los `-I` y la versión del compilador. Las
  compilaciones concurrentes publican el ELF completo de forma atómica.
- Con una placa propia, el SDK generado en la caché no incluía los headers fijos del runtime.

## [1.1.0] - 2026-09-28

Primera versión con registro de cambios; lo anterior está en el historial de git.

### Agregado

- **cli**: cumplir el contrato de línea de comandos de LINEAMIENTOS §3.2 (N-ECO-04) (`b7083e7`)

### Documentación

- **manual**: enlace relativo al header del runtime (N-ECO-17) (`8456b80`)
- **instalacion**: instalar hardboiled desde el repositorio y no por nombre (N-HARDBOILED-01) (`2920dea`)
- incorporar manual de uso integral y referencia tecnica (hardboiled) (`e47d576`)

### Mantenimiento

- **calidad**: verificar errores de Python y dependencias vulnerables (N-ECO-08, N-ECO-13) (`abf02e8`)
