"""Utility functions for TTK Bot"""
import re
from bot.config import GEOGRAPHIC_ZONES


# =================== Text Formatting Utilities ===================

def escape_markdown(text):
    """Escape markdown special characters to prevent formatting issues"""
    if not text:
        return text
    # Only escape characters that would break markdown links/formatting
    # DO NOT escape [ ] as they're needed for links
    escape_chars = ['*', '_', '~', '`']
    escaped_text = str(text)
    for char in escape_chars:
        escaped_text = escaped_text.replace(char, f'\\{char}')
    return escaped_text


def apply_strikethrough(text):
    """Apply Unicode strikethrough to text"""
    return ''.join(char + '\u0336' for char in text)


def clean_emoji_from_name(name):
    """Remove emojis from product name for cleaner display"""
    # Remove common emojis but keep the core name
    emoji_pattern = re.compile(r'[🍄☕⭐🌿💨💰📱🔒🛒🎱🪙🥝🧅]+')
    return emoji_pattern.sub('', name).strip()


# =================== Category Management Utilities ===================

def normalize_category(category_name):
    """Normalize category names to canonical format"""
    if not category_name:
        return '🌿 Flower'  # Default
    
    # Convert to lowercase and strip whitespace for comparison
    name_lower = str(category_name).lower().strip()
    
    # Comprehensive mapping of all possible category variants
    category_mappings = {
        # Flower variants
        'flower': '🌿 Flower',
        'flowers': '🌿 Flower',
        '🌿 flower': '🌿 Flower',
        '🌱 flower': '🌿 Flower',
        'bud': '🌿 Flower',
        'buds': '🌿 Flower',
        
        # Cart variants  
        'cart': '🖊️ Carts',
        'carts': '🖊️ Carts',
        '🖊️ carts': '🖊️ Carts',
        '✏️ carts': '🖊️ Carts',
        'vape': '🖊️ Carts',
        'vapes': '🖊️ Carts',
        'cartridge': '🖊️ Carts',
        'cartridges': '🖊️ Carts',
        
        # Shroom variants
        'shroom': '🍄 Shrooms',
        'shrooms': '🍄 Shrooms',
        'mushroom': '🍄 Shrooms',
        'mushrooms': '🍄 Shrooms',
        '🍄 shrooms': '🍄 Shrooms',
        
        # Pill variants
        'pill': '💊 Pills',
        'pills': '💊 Pills',
        '💊 pills': '💊 Pills',
        
        # Syrup variants
        'syrup': '🧪 Syrup',
        'syrups': '🧪 Syrup',
        '🧪 syrup': '🧪 Syrup',
        'lean': '🧪 Syrup',
        
        # Edible variants
        'edible': '🍫 Edibles',
        'edibles': '🍫 Edibles',
        '🍫 edibles': '🍫 Edibles',
        
        # Pre-roll variants
        'pre-roll': '🚬 Pre-Rolls',
        'pre-rolls': '🚬 Pre-Rolls',
        'preroll': '🚬 Pre-Rolls',
        'prerolls': '🚬 Pre-Rolls',
        '🚬 pre-rolls': '🚬 Pre-Rolls',
        'joint': '🚬 Pre-Rolls',
        'joints': '🚬 Pre-Rolls',
    }
    
    # Try to find exact match
    if name_lower in category_mappings:
        return category_mappings[name_lower]
    
    # Try partial matching for flexibility
    for key, canonical in category_mappings.items():
        if key in name_lower:
            return canonical
    
    # If no match found, return original with emoji cleaned
    return category_name


def get_category_emoji(category):
    """Map product categories to their corresponding emojis for quantity display"""
    category_emoji_map = {
        '🌿 Flower': '🌿',
        '🖊️ Carts': '🖊️',
        '🍄 Shrooms': '🍄',
        '💊 Pills': '💊',
        '🧪 Syrup': '🧪',
        '🍫 Edibles': '🍫',
        '🚬 Pre-Rolls': '🚬'
    }
    return category_emoji_map.get(category, '📦')  # Default to 📦 if category not found


def get_category(product_name):
    """Get the category a product belongs to based on its name"""
    name_lower = product_name.lower()
    
    if 'cart' in name_lower or 'vape' in name_lower:
        return '🖊️ Carts'
    elif any(keyword in name_lower for keyword in ['pre-roll', 'preroll', 'pre roll', 'joint']):
        return '🚬 Pre-Rolls'
    elif any(keyword in name_lower for keyword in ['flower', 'og', 'kush', 'dream', 'crack', 'haze']):
        return '🌿 Flower'  
    elif any(keyword in name_lower for keyword in ['pill', 'pills']):
        return '💊 Pills'
    elif any(keyword in name_lower for keyword in ['syrup', 'lean']):
        return '🧪 Syrup'
    elif any(keyword in name_lower for keyword in ['edible', 'gummy', 'chocolate', 'candy']):
        return '🍫 Edibles'
    else:
        return '🌿 Flower'  # Default to flower category


def get_product_type(category):
    """Get the product type from category for quantity button generation"""
    category_map = {
        '🌿 Flower': 'flower',
        '🖊️ Carts': 'carts', 
        '🍄 Shrooms': 'shrooms',
        '💊 Pills': 'pills',
        '🧪 Syrup': 'syrup',
        '🍫 Edibles': 'edibles',
        '🚬 Pre-Rolls': 'prerolls'
    }
    return category_map.get(category, 'flower')  # Default to flower


# =================== Quantity Display Utilities ===================

def get_quantity_display_text(quantity_type, category):
    """Get display text for quantity based on type and category"""
    # Handle different quantity type formats
    if quantity_type == '8th':
        return '3.5g (8th)'
    elif quantity_type == '7th' or quantity_type == 'quarter':
        return '7g (Quarter)'
    elif quantity_type == 'half':
        return '14g (Half)'
    elif quantity_type == 'oz' or quantity_type == 'ounce':
        return '28g (Ounce)'
    elif quantity_type == '2oz':
        return '56g (2 Ounces)'
    elif quantity_type == 'qp':
        return 'Quarter Pound'
    elif quantity_type.endswith('pc'):
        # Extract number of pieces (e.g., "1pc" -> "1 Piece")
        num = quantity_type[:-2]
        return f"{num} Piece{'s' if num != '1' else ''}"
    elif 'line' in quantity_type or 'l' in quantity_type:
        # Syrup lines
        if '2l' in quantity_type or quantity_type == '2line':
            return '2 Lines'
        elif '4l' in quantity_type or quantity_type == '4line':
            return '4 Lines'
        elif '8l' in quantity_type or quantity_type == '8line':
            return '8 Lines'
        elif quantity_type == 'pint':
            return 'Pint'
    elif quantity_type.isdigit():
        # Pills or generic quantities
        if '💊' in category or 'Pills' in category:
            return f"{quantity_type} Pill(s)"
        else:
            return f"{quantity_type} Unit(s)"
    
    # Fallback - return the quantity type as is
    return quantity_type


def parse_qty_display(qty_data):
    """
    Parse quantity callback data and return display text
    qty_data format: 'amount_productname_category_index'
    """
    try:
        parts = qty_data.split("_")
        if len(parts) >= 1:
            quantity_type = parts[0]
            return get_quantity_display_text(quantity_type, "")
        else:
            return qty_data
    except:
        return qty_data


# =================== Geographic Utilities ===================

def point_in_polygon(lat, lon, polygon_coords):
    """Check if a point (lat, lon) is inside a polygon using ray casting algorithm"""
    x, y = lon, lat
    n = len(polygon_coords)
    inside = False
    
    p1x, p1y = polygon_coords[0]
    for i in range(1, n + 1):
        p2x, p2y = polygon_coords[i % n]
        if y > min(p1y, p2y):
            if y <= max(p1y, p2y):
                if x <= max(p1x, p2x):
                    xinters = x  # Initialize with x value
                    if p1y != p2y:
                        xinters = (y - p1y) * (p2x - p1x) / (p2y - p1y) + p1x
                    if p1x == p2x or x <= xinters:
                        inside = not inside
        p1x, p1y = p2x, p2y
    return inside


def detect_region_from_coordinates(lat, lon):
    """Detect which region contains the given coordinates"""
    for zone_id, zone_data in GEOGRAPHIC_ZONES.items():
        if point_in_polygon(lat, lon, zone_data["coordinates"]):
            return zone_data["name"]
    return None  # Outside all zones


def get_address_coordinates(address):
    """Get precise coordinates for Philadelphia addresses using geocoding"""
    import urllib.parse
    import urllib.request
    import json
    
    try:
        # Clean and format the address for Philadelphia
        clean_address = address.strip()
        if not clean_address.lower().endswith(('philadelphia', 'philly', 'pa')):
            clean_address = f"{clean_address}, Philadelphia, PA"
        
        # URL encode the address for the geocoding request
        encoded_address = urllib.parse.quote(clean_address)
        
        # Use Nominatim (OpenStreetMap) free geocoding service with JSON v2 format for higher precision
        geocoding_url = f"https://nominatim.openstreetmap.org/search?q={encoded_address}&format=jsonv2&limit=1&countrycodes=us&addressdetails=1"
        
        # Make the request with a proper user agent
        req = urllib.request.Request(geocoding_url)
        req.add_header('User-Agent', 'TastyKakes-Bot/1.0')
        
        with urllib.request.urlopen(req, timeout=5) as response:
            data = json.loads(response.read().decode())
            
            if data and len(data) > 0:
                result = data[0]
                lat = float(result.get('lat'))
                lon = float(result.get('lon'))
                return lat, lon
            else:
                print(f"⚠️ Geocoding returned no results for: {address}")
                return None, None
                
    except Exception as e:
        print(f"❌ Geocoding error for address '{address}': {e}")
        return None, None
