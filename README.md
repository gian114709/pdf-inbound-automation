# PDF Inbound Automation

Automatización en Python para transformar instrucciones de preparación de envíos en un reporte con unidades completas. Proyecto de Gian Franco Oliva, adaptado a una demostración sin datos comerciales.

## Qué muestra
- Extracción de PDF con pdfplumber/pypdf y reconocimiento de filas.
- Cálculo de packs explícitos, validación de totales y generación de PDF con ReportLab.
- Registro de estado en SQLite para evitar conversiones repetidas, historial CSV y reintentos.
- Interfaz de escritorio y observación de carpetas como opciones del programa.

## Probar
Python 3.11 o superior. Crear un entorno virtual e instalar `pip install -r requirements.txt`. Ejecutar `python -m unittest test_inbound_automation -v`.

Los tests usan datos inventados y carpetas temporales; no activan el observador ni tareas de Windows. `example-input.txt` contiene el ejemplo sintético. Ejecutar `python inbound_automation.py --help` para consultar opciones; configurar carpetas de prueba antes de usar el modo observador.

## Alcance
Reconoce un formato específico de PDF de texto; no es OCR universal. Las diferencias entre cantidades declaradas y filas se tratan como errores. No se incluyen documentos originales, bases, historiales, binarios ni tareas programadas. Los ejemplos no representan operaciones reales. Desarrollo asistido por IA; revisión funcional documentada en las pruebas.

[Portfolio](https://gian-oliva-datos-desarrollo.gianoliva9.chatgpt.site/)
