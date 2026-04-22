import azure.functions as func
import logging
import pyodbc
import os

app = func.FunctionApp()

@app.route(route="whatsapp_webhook", auth_level=func.AuthLevel.ANONYMOUS)
def whatsapp_webhook(req: func.HttpRequest) -> func.HttpResponse:
    logging.info('Mensaje recibido de Twilio (V2)')

    # 1. Obtener datos del mensaje (Twilio envía en formato form-urlencoded)
    try:
        req_body = req.form
        from_number = req_body.get('From', '')
        user_message = req_body.get('Body', '').strip().lower()
    except Exception as e:
        logging.error(f"Error al parsear el mensaje: {e}")
        return func.HttpResponse("Error interno", status_code=500)

    # Quitar 'whatsapp:' del número si viene
    if from_number.startswith('whatsapp:'):
        from_number = from_number.replace('whatsapp:', '')

    # Si no hay número de teléfono, error
    if not from_number:
        return func.HttpResponse("No se pudo identificar tu número", status_code=200)

    # 2. Conectar a la base de datos
    conn_str = os.environ.get("SQL_CONNECTION_STRING", "")
    if not conn_str:
        logging.error("Falta cadena de conexión en variables de entorno")
        return func.HttpResponse("Error de configuración", status_code=500)

    try:
        conn = pyodbc.connect(conn_str)
        cursor = conn.cursor()
    except Exception as e:
        logging.error(f"Error conectando a BD: {e}")
        return func.HttpResponse("Error técnico, intenta más tarde", status_code=200)

    # 3. Buscar empleado por número de teléfono
    cursor.execute("SELECT EmployeeID, FullName, Salary, DocumentLast4 FROM Employees WHERE PhoneNumber = ? AND IsActive = 1", from_number)
    empleado = cursor.fetchone()
    if not empleado:
        cursor.close()
        conn.close()
        return func.HttpResponse("❌ No estás registrado en el sistema. Contacta a RRHH.", status_code=200)

    employee_id, full_name, salary, doc_last4 = empleado

    # 4. Verificar si ya tiene un adelanto activo (pagado o aprobado, no descontado)
    cursor.execute("SELECT COUNT(*) FROM Requests WHERE EmployeeID = ? AND Status IN ('APPROVED','PAID') AND IsDeducted = 0", employee_id)
    active_count = cursor.fetchone()[0]
    if active_count > 0:
        cursor.close()
        conn.close()
        return func.HttpResponse("⚠️ Ya tienes un adelanto activo pendiente de descuento. Debes esperar a que se descuente en tu próxima nómina.", status_code=200)

    # 5. Calcular el 20% del salario
    max_amount = salary * 0.20

    # 6. Lógica de conversación (sesión en memoria)
    if not hasattr(whatsapp_webhook, "sesiones"):
        whatsapp_webhook.sesiones = {}

    sesion = whatsapp_webhook.sesiones.get(from_number, {"estado": "inicio", "employee_id": None})

    if sesion["estado"] == "inicio":
        # Pedir autenticación
        whatsapp_webhook.sesiones[from_number] = {"estado": "esperando_auth", "employee_id": None}
        cursor.close()
        conn.close()
        return func.HttpResponse("💰 Bienvenido a **La Salvadita**. Para solicitar un adelanto, ingresa tu número de empleado y los últimos 4 dígitos de tu cédula, separados por un espacio.\nEjemplo: `12345 6789`", status_code=200)

    elif sesion["estado"] == "esperando_auth":
        # Validar autenticación
        parts = user_message.split()
        if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
            return func.HttpResponse("❌ Formato incorrecto. Debes escribir tu número de empleado y los últimos 4 dígitos de tu cédula, separados por un espacio.\nEjemplo: `12345 6789`", status_code=200)

        emp_num = int(parts[0])
        last4 = parts[1]

        # Verificar contra la base de datos
        cursor.execute("SELECT EmployeeID FROM Employees WHERE EmployeeID = ? AND DocumentLast4 = ? AND IsActive = 1", emp_num, last4)
        auth_emp = cursor.fetchone()
        if not auth_emp or auth_emp[0] != employee_id:
            # No coincide con el número de teléfono o cédula incorrecta
            whatsapp_webhook.sesiones.pop(from_number, None)
            cursor.close()
            conn.close()
            return func.HttpResponse("❌ Autenticación fallida. Verifica tu número de empleado y cédula.", status_code=200)

        # Autenticado, pasar a pedir monto
        whatsapp_webhook.sesiones[from_number] = {"estado": "esperando_monto", "employee_id": employee_id}
        cursor.close()
        conn.close()
        return func.HttpResponse(f"✅ Autenticación exitosa. Tienes disponible hasta ₡{max_amount:,.0f} (20% de tu salario).\n¿Cuánto deseas solicitar? Escribe solo el número (ej. `50000`).", status_code=200)

    elif sesion["estado"] == "esperando_monto":
        # Validar que el mensaje sea un número
        if not user_message.isdigit():
            return func.HttpResponse("❌ Debes escribir un número válido (solo dígitos). Ejemplo: `50000`", status_code=200)

        requested = float(user_message)
        if requested <= 0:
            return func.HttpResponse("❌ El monto debe ser mayor a cero.", status_code=200)
        if requested > max_amount:
            return func.HttpResponse(f"❌ El monto solicitado excede el límite del 20% de tu salario. Máximo permitido: ₡{max_amount:,.0f}.", status_code=200)

        # Registrar solicitud
        try:
            cursor.execute("INSERT INTO Requests (EmployeeID, Amount, Status, PercentageApplied) VALUES (?, ?, 'APPROVED', 20.00)", employee_id, requested)
            conn.commit()
            logging.info(f"Solicitud aprobada: {full_name} - ₡{requested}")
        except Exception as e:
            logging.error(f"Error al insertar solicitud: {e}")
            cursor.close()
            conn.close()
            return func.HttpResponse("❌ Error al registrar tu solicitud. Intenta más tarde.", status_code=200)

        # Limpiar sesión
        whatsapp_webhook.sesiones.pop(from_number, None)
        cursor.close()
        conn.close()

        # Respuesta final
        return func.HttpResponse(f"✅ ¡Listo! Tu solicitud de adelanto por ₡{requested:,.0f} ha sido aprobada.\nEl equipo de finanzas realizará el depósito en las próximas 24 horas hábiles. Se descontará de tu próxima nómina.\nGracias por usar **La Salvadita**.", status_code=200)

    else:
        # Estado desconocido, reiniciar
        whatsapp_webhook.sesiones.pop(from_number, None)
        cursor.close()
        conn.close()
        return func.HttpResponse("Para iniciar una nueva solicitud, escribe 'ADELANTO'", status_code=200)