package com.atuncode.mobile.ui

import android.app.Application
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.atuncode.mobile.data.AtunClient
import com.atuncode.mobile.data.Settings
import com.atuncode.mobile.data.SettingsStore
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch

data class ChatMessage(val role: String, val text: String)

data class ChatState(
    val messages: List<ChatMessage> = emptyList(),
    val busy: Boolean = false,
    val error: String? = null,
    val settings: Settings = Settings(),
    val session: String = "",
)

class ChatViewModel(app: Application) : AndroidViewModel(app) {
    private val store = SettingsStore(app)
    private val _state = MutableStateFlow(ChatState())
    val state: StateFlow<ChatState> = _state.asStateFlow()

    init {
        viewModelScope.launch {
            val s = store.flow.first()
            _state.value = _state.value.copy(settings = s, session = s.session)
        }
    }

    fun saveSettings(settings: Settings) {
        viewModelScope.launch {
            store.save(settings)
            _state.value = _state.value.copy(settings = settings, session = settings.session, error = null)
        }
    }

    fun send(text: String, edit: Boolean) {
        val current = _state.value
        if (current.busy || text.isBlank()) return
        if (!current.settings.configured) {
            _state.value = current.copy(error = "Set the server URL, token and project in Settings first.")
            return
        }
        _state.value = current.copy(
            messages = current.messages + ChatMessage("user", text),
            busy = true,
            error = null,
        )
        viewModelScope.launch {
            try {
                val client = AtunClient(current.settings)
                val result = client.ask(text, edit, current.session.ifBlank { null })
                _state.value = _state.value.copy(
                    messages = _state.value.messages + ChatMessage("assistant", result.answer),
                    busy = false,
                    session = result.session,
                )
                if (result.session.isNotBlank()) {
                    store.save(current.settings.copy(session = result.session))
                }
            } catch (e: Exception) {
                _state.value = _state.value.copy(
                    busy = false,
                    error = e.message ?: "request failed",
                )
            }
        }
    }

    fun clearError() {
        _state.value = _state.value.copy(error = null)
    }
}
