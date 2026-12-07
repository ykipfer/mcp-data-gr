import truststore


def test_client_verifies_against_os_trust_store(load_main):
    """TLS uses the OS certificate store, so TLS-inspecting antivirus or proxies work."""
    module = load_main(None)
    ssl_context = module._client._transport._pool._ssl_context
    assert isinstance(ssl_context, truststore.SSLContext)
