# Agente proactivo de entrenamiento: flujo de notificaciones

Fecha: 4 de octubre de 2026

## Objetivo

Que el agente de entrenamiento actúe por iniciativa propia:

1. Tras cada entrenamiento sincronizado en intervals.icu (desde el reloj Suunto), enviarte un mensaje útil por Telegram con un resumen y la opción de registrar RPE y una nota.
2. Cada semana, enviarte por email un resumen con la narrativa de la semana.

## Principios de diseño

- **El agente de entrenamiento ya tiene acceso a Supabase.** No se le empaqueta ni se le envía historial. Solo se le avisa de qué ha pasado (el `activity_id` nuevo, o la semana a resumir) y él decide qué consultar.
- **Un único registro por actividad.** El RPE y la nota actualizan la misma fila de `activity_events` en Supabase y además se escriben en el workout original de intervals.icu. No hay una tabla aparte para las notas.
- **Los botones y la escritura de datos son código normal, sin LLM.** Guardar un RPE es una llamada determinista a una API. El agente solo interviene para redactar el resumen (y, si se quiere, para limpiar notas de texto libre).
- **Las funciones son transporte.** Reciben eventos, deduplican, llaman al agente, formatean el mensaje para el canal y escriben los datos de vuelta.

## Flujo por actividad

1. Terminas el entrenamiento y Suunto lo sincroniza con intervals.icu.
2. intervals.icu detecta la actividad analizada y llama al webhook de Supabase (función `intervals-webhook`).
3. La función verifica el secreto del webhook y descarta actividades demasiado cortas (por ejemplo, menos de 5 minutos).
4. Deduplica con un `insert ... on conflict do nothing` sobre `activity_events` usando el `activity_id`. Si no inserta nada, el evento estaba repetido y la función termina.
5. Responde 200 a intervals.icu de inmediato y sigue el trabajo en segundo plano.
6. Avisa al agente de entrenamiento pasándole únicamente el `activity_id`.
7. El agente consulta en Supabase lo que considere relevante (historial reciente, sesiones similares, tendencia de fatiga, RPE y notas anteriores) y devuelve el texto del resumen.
8. La función guarda el resumen en la fila y envía el mensaje de Telegram con botones de RPE (1 a 10) y un botón "Añadir nota".
9. Si la llamada al agente falla o tarda demasiado, se envía un resumen simple con las cifras para que el mensaje llegue igualmente.
10. Si el entrenamiento llega de madrugada, el mensaje se guarda y se envía por la mañana (horas de silencio).

## Interacción por Telegram

**RPE (botón):**

1. Pulsas un botón. Telegram llama a `telegram-webhook` con un dato tipo `rpe:<activity_id>:7` (el límite de Telegram es 64 bytes).
2. La función comprueba que el chat es el tuyo.
3. Actualiza `rpe` y `status` en la fila de `activity_events`.
4. Hace el PUT a la actividad en intervals.icu con el RPE.
5. Edita el mensaje original para mostrar "RPE 7 guardado".

**Nota (texto libre):**

1. Pulsas "Añadir nota". La función inserta en `pending_input` el `chat_id`, el `activity_id` y una caducidad de 30 minutos.
2. Escribes la nota como mensaje normal.
3. La función busca en `pending_input` a qué actividad corresponde, actualiza `note` en la misma fila de `activity_events` y escribe la nota en el workout de intervals.icu.
4. Borra la fila de `pending_input` y confirma en el chat.

`pending_input` solo sirve para saber a qué actividad pertenece el siguiente mensaje de texto. El dato definitivo vive en `activity_events` y en intervals.icu.

## Resumen semanal por email

1. Un job `pg_cron` de Supabase se dispara el lunes por la mañana y llama a la función `weekly-recap`.
2. La función no reúne datos. Solo avisa al agente de que toca la recapitulación semanal e indica la fecha de inicio de la semana.
3. El agente consulta en Supabase lo que necesite (carga, tendencia, sesiones omitidas, actividades sin RPE, RPE frente a carga) y escribe la narrativa.
4. La función la envía por email (Resend, Postmark o similar) y la guarda en `weekly_recaps`, que también evita envíos dobles.
5. Aviso: `pg_cron` trabaja en UTC. El cambio de hora en Madrid (25 de octubre) desplazará el envío una hora, salvo que se ajuste la programación o se ejecute cada hora y la función compruebe la hora local.

## Esquema de tablas en Supabase

```sql
create table activity_events (
  activity_id text primary key,          -- id de intervals.icu, también clave de deduplicación
  status text not null default 'summarizing',
    -- summarizing | awaiting_rpe | awaiting_note | done
  summary text,
  rpe smallint check (rpe between 1 and 10),
  feel smallint check (feel between 1 and 5),
  note text,
  tg_chat_id bigint,
  tg_message_id bigint,
  created_at timestamptz default now(),
  updated_at timestamptz default now()
);

-- una fila por chat: "mi próximo mensaje de texto es una nota para X"
create table pending_input (
  chat_id bigint primary key,
  activity_id text references activity_events(activity_id),
  expecting text not null default 'note',
  expires_at timestamptz not null
);

create table weekly_recaps (
  week_start date primary key,
  content text,
  sent_at timestamptz
);
```

## Funciones

| Función | Qué hace |
|---|---|
| `intervals-webhook` | Verifica secreto, filtra, deduplica, avisa al agente, envía el mensaje |
| `telegram-webhook` | Procesa botones de RPE y notas, escribe en Supabase e intervals.icu |
| `weekly-recap` | Avisa al agente de la semana a resumir y envía el email |
| `rpe-link` (opcional) | Enlaces firmados para registrar RPE desde email |
| `inbound-email` (opcional) | Recibe respuestas por email como notas |

Capa de canales: una interfaz común `notify(channel, { text, actions })`. Telegram convierte las acciones en botones; el email, en enlaces firmados. Si falla Telegram, se puede caer a email.

## Seguridad

- Verificar el secreto del webhook de intervals.icu.
- Comprobar el `chat_id` de Telegram en cada llamada antes de escribir nada.
- En el email, los enlaces de RPE deben abrir una página de confirmación y guardar con POST, para que los escáneres de enlaces no registren valores por error.
- Cuando el agente actúe sin supervisión, que sea de solo lectura. Cualquier cambio de plan debe ser un botón que pulses tú.

## Puntos a verificar antes de implementar

1. Nombres exactos de los eventos del webhook de intervals.icu (actividad subida frente a analizada). La recomendación es disparar con la analizada.
2. Nombres de los campos en el PUT de la actividad. Mi recuerdo es `icu_rpe` para el RPE y `feel` para la sensación, pero hay que confirmarlo en la documentación o inspeccionando una petición de la web.
3. Dónde guardar la nota en intervals.icu: descripción de la actividad o comentario.
4. Cómo se invoca al agente de entrenamiento desde código (endpoint HTTP o API) y cómo accede a Supabase, con permisos de solo lectura.
5. Procesamiento en segundo plano tras responder 200 al webhook (`EdgeRuntime.waitUntil` o una cola con `pgmq`).

## Siguientes pasos

1. Migración SQL con las tres tablas.
2. Función `intervals-webhook` con deduplicación y llamada al agente.
3. Bot de Telegram y función `telegram-webhook` (RPE y notas).
4. Job semanal y envío por email.
