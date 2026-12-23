// Carga inicial del estado compartido. Vive aparte de app.js (que toca el DOM) para poder probarla con Node.

import { api } from "./api.js";
import { store } from "./state.js";

/** Llena `store` con lo que necesitan las vistas: estado del motor, empresa activa, casos y política.
 *
 * La política exige rol de revisor. Sin acceso queda en null y la interfaz sigue: el Laboratorio
 * funciona sin clave. Cualquier otro error sí impide arrancar. */
export async function loadStore() {
  const [health, profile, scenarios, policy] = await Promise.all([
    api.health(),
    api.profile(),
    api.scenarios(),
    api.policy().catch((e) => {
      if (e.status === 401 || e.status === 403) return null;
      throw e;
    }),
  ]);
  Object.assign(store, { health, profile, scenarios, policy });
  return store;
}
