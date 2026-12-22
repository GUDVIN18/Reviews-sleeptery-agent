class MarketplaceError(Exception):
    def __init__(self, status):
        self.status = status
        super().__init__(f"HTTP {status}")
