# Línea base de rendimiento del emulador

Ejecutá el comando desde el repositorio con el entorno de desarrollo sincronizado.

```sh
uv run --locked python -m scripts.benchmark_emulator --samples 5
```

El comando compila `tests/fixtures/hwloop.c` para RV32I y RV32IC con Zig. La
opción `--cc` permite elegir otro compilador. El JSON registra sistema,
Python, Unicorn y versión del compilador junto con las mediciones.

- **Headless.** Mide desde el primer `wfi` hasta que el firmware termina. El
  caso `timer` aplica un guion en el primer vencimiento y termina después de
  64 vencimientos. El caso `wfi` desactiva el timer y espera la UART en el ciclo
  5 000 000. La medición excluye compilación, carga y calentamiento.
- **Pausa.** Mide el tiempo entre encolar `CmdPause` y recibir
  `EvtCpuSuspended`, tras el primer evento de progreso. El caso `timer` deja
  correr el temporizador. El caso `wfi` espera una entrada sin eventos
  programados. Se mide el runner con el historial desactivado.

## Resultados del 27 de noviembre de 2026

Cinco muestras por fila en un Intel Xeon E5-2630 v3, Linux 7.2.13 x86-64,
Python 3.12.11, Unicorn 2.1.4 y Zig 0.16.0. Los tiempos dependen de la carga
del host y sirven como referencia al repetir la medición en el mismo equipo.

| ISA | Modo | Caso | Instr./s mediana | Pausa mediana (ms) | Pausa máxima (ms) |
| --- | --- | --- | ---: | ---: | ---: |
| RV32I | Bloque | Timer | 640 860 | 2,101 | 8,620 |
| RV32I | Instrucción | Timer | 298 155 | 3,120 | 10,770 |
| RV32I | Bloque | WFI | 118 051 | 21,518 | 21,868 |
| RV32I | Instrucción | WFI | 138 219 | 21,418 | 22,162 |
| RV32IC | Bloque | Timer | 536 356 | 2,745 | 5,092 |
| RV32IC | Instrucción | Timer | 307 044 | 3,491 | 10,679 |
| RV32IC | Bloque | WFI | 96 899 | 21,687 | 21,854 |
| RV32IC | Instrucción | WFI | 145 702 | 21,522 | 22,263 |

En RV32IC, la primera medición del caso con timer arrojó 62 402 instrucciones
en modo rápido y 48 691 por instrucción. Después de corregir el conteo de
bloques, ambos registraron 48 691 instrucciones y 1 280 887 ciclos durante la
medición. En el caso WFI registraron 713 instrucciones y 5 000 224 ciclos.

El guion que llega un ciclo después del vencimiento del timer se sirve un
ciclo más tarde en modo rápido. Para entonces el emulador ya entró al vector
de IRQ y atiende el guion al final del bloque con `li` y `j`. Los estímulos que
llegan mientras la CPU duerme se atienden en el ciclo pedido. Los dos modos
coinciden en la parada final, los contadores, la UART y el estado MMIO en los
casos probados. [Pruebas diferenciales](../tests/test_fastmode.py).
