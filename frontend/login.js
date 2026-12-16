'use strict';
document.getElementById('loginForm').addEventListener('submit', async event => {
  event.preventDefault();
  const button = document.getElementById('loginButton');
  const message = document.getElementById('message');
  button.disabled = true;
  message.textContent = '';
  try {
    const response = await fetch('/api/auth/login', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({username: document.getElementById('username').value.trim(),
                            password: document.getElementById('password').value})
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || '登录未完成，请重试');
    location.replace('/');
  } catch (error) {
    message.textContent = error.message || '连接失败，请稍后再试';
  } finally {
    document.getElementById('password').value = '';
    button.disabled = false;
  }
});
