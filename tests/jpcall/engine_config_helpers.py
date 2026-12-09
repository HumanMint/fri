

def environment():
    return {
        'JPCALL_OPENAI_API_KEY': 'synthetic-openai-secret',
        'TWILIO_ACCOUNT_SID': 'AC' + '1' * 32,
        'TWILIO_API_KEY_SID': 'SK' + '2' * 32,
        'TWILIO_API_KEY_SECRET': 'synthetic-rest-secret',
        'TWILIO_AUTH_TOKEN': 'synthetic-webhook-secret',
        'TWILIO_FROM_NUMBER': '+81312345678',
        'JPCALL_PUBLIC_BASE_URL': 'https://calls.example.test',
        'JPCALL_REALTIME_VOICE': 'marin',
        'JPCALL_TRANSCRIBE_MODEL': 'gpt-4o-transcribe',
        'JPCALL_TEXT_MODEL': 'gpt-5-mini',
    }
