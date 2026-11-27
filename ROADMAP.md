# Hoja de ruta de hardboiled

Revisión del 26 de noviembre de 2026 sobre `4081523` (`1.1.0` más cambios sin publicar).

## Diagnóstico

Hardboiled ya cubre el ciclo de un trabajo práctico de sistemas embebidos. Compila C para RISC-V, depura con DWARF, simula MMIO e interrupciones y evalúa firmware por ciclos. La separación entre `Machine`, el runner y las interfaces permite que la TUI, el panel web y Cyberdeck compartan la misma máquina y su reloj. El proyecto cuenta con tutoriales, ejemplos de firmware y CI multiplataforma, con trabajos dedicados a Chromium y a la instalación como `uv tool`.

La prioridad es que el alumno pueda confiar en el binario que está ejecutando y recuperar una sesión después de un error. Después conviene afianzar las prácticas con periféricos interactivos y documentar los contratos que ya usa la cátedra. [Arquitectura](README.md#arquitectura) · [CI](.github/workflows/ci.yml) · [Cambios sin publicar](CHANGELOG.md#sin-publicar).

## P0 · Corregir el ciclo de edición y depuración

### 1. Invalidar la caché y recargar con las dependencias reales

**Implementado el 27 de noviembre de 2026.** La caché usa las dependencias de cada unidad y la versión del compilador. La TUI vigila el mismo manifiesto. Cada compilación se publica desde un directorio temporal exclusivo y la limpieza usa la fecha del último acceso al manifiesto. [Caché](src/hardboiled/buildcache.py) · [Recarga](src/hardboiled/watch.py) · [Compilación](src/hardboiled/toolchain.py).

- Las pruebas con Zig cubren la edición de un encabezado transitivo y la recarga en el runner, el sombreado de encabezados, la reutilización del ELF, la recuperación de un manifiesto faltante, la compilación concurrente y la limpieza por último uso. Se verificó el formato de dependencias con GCC del sistema. La ejecución completa con GCC para RISC-V queda para un entorno con esa toolchain. [Pruebas de compilación](tests/test_toolchain.py) · [Pruebas de recarga](tests/test_reload.py).

### 2. Recuperar sesiones con archivos de breakpoints dañados

**Implementado el 27 de noviembre de 2026.** La TUI avisa si el archivo está dañado o tiene una versión desconocida. En archivos de versión 1 con entradas mezcladas, restaura las válidas y avisa cuántas descartó. El guardado usa un temporal en el mismo directorio y conserva el archivo anterior ante un fallo de reemplazo o una versión desconocida. [Persistencia](src/hardboiled/core/session.py) · [Inicio del runner](src/hardboiled/core/runner.py).

- Las pruebas cubren el inicio con JSON truncado, raíces de tipo incorrecto y versiones desconocidas, además de la restauración de puntos de versión 1 con condiciones, conteos y rutas relativas tras mover el proyecto. [Pruebas de sesión](tests/test_session.py).

## P1 · Preparar las prácticas y la próxima entrega

### 3. Probar la recuperación del panel web y de Cyberdeck

**Implementado y verificado con pruebas automatizadas el 27 de noviembre de 2026.** El teclado conserva una pulsación durante reinicio, recarga de firmware o paso atrás mientras alguna pestaña la sostenga. Cyberdeck admite varias conexiones autenticadas y baja la IRQ cuando se retira la última solicitud activa. [Panel web](docs/panel_web.md) · [Cyberdeck](docs/cyberdeck.md).

- El escenario de Chromium con firmware real cubre reinicio, recarga y liberación tras recargar la pestaña. La prueba WebSocket de Cyberdeck cubre dos clientes, pérdida de conexión por timeout y reconexión. La corrida local usó Playwright 1.64.1 con Chrome for Testing 156.0.8078.4, WebSockets 17.4 y Unicorn 2.1.4. [Prueba de navegador](tests/test_web_browser.py) · [Prueba de Cyberdeck](tests/test_remote.py) · [CI](.github/workflows/ci.yml).
- **Pendiente de verificación física:** emparejar Cyberdeck en una red de aula, interrumpir y restablecer el Wi-Fi, comprobar que el firmware vuelve a recibir entradas y registrar las versiones de Android y de la app. Los teléfonos detectados por ADB requieren autorización en el dispositivo.

### 4. Unificar la documentación de uso y validar la instalación de la entrega

**Implementado el 27 de noviembre de 2026.** `MANUAL.md` es la referencia de uso. El índice de la ubicación anterior conserva los enlaces a las secciones. Las especificaciones describen los contratos vigentes del panel y Cyberdeck y marcan el IPC genérico como propuesta. [Manual](MANUAL.md) · [Índice anterior](docs/manual_de_uso.md) · [Panel](specs/02_aplicacion_web.md) · [Cyberdeck](specs/03_aplicacion_android.md) · [IPC genérico](specs/01_protocolo_perifericos_externos.md).

- `websockets` es una dependencia directa. El smoke test valida y compila los ejemplos de las dos guías, ejecuta el firmware de Cyberdeck con una cuota de instrucciones y verifica que el panel instalado sirve sus tres recursos y publica el saludo del LCD por WebSocket. Release prueba el mismo wheel que sube como artefacto. La prueba completa de instalación pasó en Linux. [Metadatos](pyproject.toml) · [Smoke test](scripts/smoke_install.py) · [Workflow de release](.github/workflows/release.yml).

## P2 · Proteger la equivalencia del emulador antes de ampliarlo

### 5. Extender las pruebas diferenciales de ejecución

El modo rápido ya se compara con el modo por instrucción para varios ELF, trampas y breakpoints. La suite diferencial es el punto de partida para cubrir los límites donde se cruzan los bloques de ejecución, los estímulos y las interrupciones. [CPU](src/hardboiled/core/cpu.py) · [Pruebas diferenciales](tests/test_fastmode.py) · [Guiones por ciclo](src/hardboiled/script.py).

- Añadir casos acotados con instrucciones comprimidas, entradas por guion cerca de un vencimiento del timer y despertar de `wfi`. Comparar salida UART, estado MMIO, motivo y dirección de parada, y los ciclos donde el contrato exige igualdad.
- Medir el rendimiento headless y la latencia de pausa sobre esos casos antes de extraer responsabilidades de `Cpu` o modificar sus hooks. Registrar versión de Unicorn y compilador para poder repetir la medición.
- **Cierre:** las comparaciones corren en CI y cualquier diferencia temporal se explica con un caso de prueba. Los cambios de rendimiento se pueden contrastar con una línea base reproducible.

## Secuencia propuesta

| Entrega | Dependencia | Esfuerzo orientativo |
| --- | --- | --- |
| Caché y recarga | Empezar con el caso confirmado, luego resolver compilación concurrente y limpieza | 2–4 días |
| Persistencia de sesión | Puede avanzar en paralelo con la caché | ½–1 día |
| Recuperación web y móvil | Acordar el comportamiento de entradas y disponer de un teléfono para la prueba de aula | 1–3 días |
| Documentación e instalación | Incorporar el comportamiento acordado y verificar el artefacto en CI | 1–2 días |
| Equivalencia del emulador | Completar antes de tocar los modos de ejecución | 2–4 días |

El siguiente punto de implementación es extender las pruebas diferenciales del emulador. La prueba de Cyberdeck en el aula sigue pendiente de un teléfono autorizado. Los periféricos nuevos y el IPC genérico quedan en el backlog hasta que haya una práctica concreta que justifique su incorporación. [Backlog histórico](qol.md).

## Verificación de esta revisión

- `ruff check`, `ruff format --check` y `mypy` pasaron. En `pytest` pasaron 619 pruebas entre la corrida general y la repetición del caso del teclado matricial con la caché de la aplicación en un directorio escribible.
- Seis pruebas de integración web y móvil quedaron bloqueadas porque el entorno impide abrir sockets TCP locales. La construcción aislada del wheel quedó bloqueada al resolver `hatchling` por DNS. La prueba con Chromium quedó omitida por configuración.
