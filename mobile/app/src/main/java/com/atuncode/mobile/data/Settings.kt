package com.atuncode.mobile.data

import android.content.Context
import androidx.datastore.preferences.core.edit
import androidx.datastore.preferences.core.stringPreferencesKey
import androidx.datastore.preferences.preferencesDataStore
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.map

private val Context.dataStore by preferencesDataStore(name = "atun_settings")

/** What the app needs to reach an atun server: base URL, bearer token and the project folder under ATUN_REMOTE_ROOT. */
data class Settings(
    val serverUrl: String = "",
    val token: String = "",
    val project: String = "",
    val session: String = "",
) {
    val configured: Boolean get() = serverUrl.isNotBlank() && token.isNotBlank() && project.isNotBlank()
}

class SettingsStore(private val context: Context) {
    private val urlKey = stringPreferencesKey("server_url")
    private val tokenKey = stringPreferencesKey("token")
    private val projectKey = stringPreferencesKey("project")
    private val sessionKey = stringPreferencesKey("session")

    val flow: Flow<Settings> = context.dataStore.data.map { p ->
        Settings(
            serverUrl = p[urlKey].orEmpty(),
            token = p[tokenKey].orEmpty(),
            project = p[projectKey].orEmpty(),
            session = p[sessionKey].orEmpty(),
        )
    }

    suspend fun save(settings: Settings) {
        context.dataStore.edit { p ->
            p[urlKey] = settings.serverUrl.trim().trimEnd('/')
            p[tokenKey] = settings.token.trim()
            p[projectKey] = settings.project.trim()
            p[sessionKey] = settings.session.trim()
        }
    }
}
