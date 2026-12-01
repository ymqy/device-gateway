"""OAuth 2.1 for DeviceGateway: DCR / authorize (Owner password) / token / revoke.

Built on the mcp SDK's auth framework (`create_auth_routes` + bearer middleware);
this package supplies `OAuthProvider` (backed by `GatewayDB` + salted scrypt
credentials) and the CSRF-protected Owner approval page.
"""
